from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import math
import os
import re
import tempfile
import unicodedata
from collections import Counter
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from nyanpasu_memory.knowledge import Knowledge, KnowledgeOutput, KnowledgePoint
from nyanpasu_memory.reviewers import Observation, ProfileRecord, ReviewerInput, ReviewerProfile
from nyanpasu_memory.search import bm25_scores, tokenize, topic_terms

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator, Sequence

logger = logging.getLogger(__name__)
SOURCE_BODY_MAX_CHARS = 16_000
MEMORY_FORMAT = 3
_ID = re.compile(r"[0-9a-f]{32}\Z")


class MemoryDenied(PermissionError):
    """The caller has no memory contribution domain."""


class MemoryNotFound(LookupError):
    """A source is absent from the caller's visible memory set."""


class MemoryConflict(ValueError):
    """A background result was computed from an outdated memory snapshot."""


def _strings(values: Sequence[str], field: str, *, casefold: bool = False) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)):
        raise ValueError(f"{field} must be a list of strings")
    normalized = set()
    for value in values:
        if not isinstance(value, str) or not value.strip() or len(value) > 4096 or "\x00" in value:
            raise ValueError(f"{field} must contain nonempty strings of at most 4096 characters")
        value = unicodedata.normalize("NFC", value).strip()
        normalized.add(value.casefold() if casefold else value)
    return tuple(sorted(normalized))


@dataclass(frozen=True)
class MemoryAccess:
    """An audience assigned by the service, never accepted from model output.

    read_domains grants recall. write_domain is the destination for the service's
    background producer; it does not grant the serving agent a memory write tool.
    Topics and repository paths do not alter these permissions.
    """

    read_domains: tuple[str, ...] = ()
    write_domain: str | None = None

    def __post_init__(self) -> None:
        domains = _strings(self.read_domains, "read_domains")
        object.__setattr__(self, "read_domains", domains)
        if self.write_domain is not None and self.write_domain not in domains:
            raise ValueError("write_domain must be one of read_domains")

    def to_dict(self) -> dict[str, Any]:
        return {"read_domains": list(self.read_domains), "write_domain": self.write_domain}


@dataclass(frozen=True)
class Participation:
    repository: str
    actor: str
    role: str
    path: str
    detail: str
    observed_at: str
    url: str


@dataclass(frozen=True)
class MemorySource:
    id: str
    domain: str
    task_id: str
    context_key: str
    context_generation: int
    source_order: float
    title: str
    body: str
    topics: tuple[str, ...]
    sources: tuple[str, ...]
    revision: str
    updated_at: str
    complete: bool

    @property
    def content_revision(self) -> str:
        return hashlib.sha256(_json([self.title, self.body, self.topics])).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        for key in ("topics", "sources"):
            data[key] = list(data[key])
        return data


@dataclass(frozen=True)
class MemorySourceCheckpoint(MemorySource):
    input_digest: str
    cursor: int
    task_digests: dict[str, str] = field(default_factory=dict)
    compacting: bool | None = None


@dataclass(frozen=True)
class KnowledgeBatch:
    """All conclusions drawn from one version of a source, committed together."""

    id: str
    domain: str
    context_key: str
    context_generation: int
    points: tuple[KnowledgePoint, ...]
    source_revisions: dict[str, str]
    revision: str
    updated_at: str
    stale: bool = False

    @property
    def sources(self) -> tuple[str, ...]:
        return tuple(self.source_revisions)

    @property
    def input_digest(self) -> str:
        return _source_digest(self.source_revisions)

    def entries(self) -> Iterator[Knowledge]:
        for point in self.points:
            key = [self.id, point.audience, point.subject.casefold()]
            yield Knowledge(
                **point.model_dump(),
                id=hashlib.sha256(_json(key)).hexdigest()[:32],
                revision=hashlib.sha256(_json([point.model_dump(), self.source_revisions])).hexdigest(),
                domain=self.domain,
                context_key=self.context_key,
                context_generation=self.context_generation,
                sources=list(self.sources),
                updated_at=self.updated_at,
                stale=self.stale,
            )


@dataclass(frozen=True)
class MemorySnapshot:
    domain: str
    context_key: str
    context_generation: int
    sources: tuple[MemorySource, ...]
    knowledge: KnowledgeBatch | None

    @property
    def source_revisions(self) -> dict[str, str]:
        return {source.id: source.content_revision for source in self.sources}

    @property
    def input_digest(self) -> str:
        return _source_digest(self.source_revisions)


def _json(data: Any) -> bytes:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _source_digest(revisions: dict[str, str]) -> str:
    return hashlib.sha256(_json(revisions)).hexdigest()


def _source_id(domain: str, context_key: str, context_generation: int) -> str:
    return hashlib.sha256(_json(["source", domain, context_key, context_generation])).hexdigest()[:32]


def _context(context_key: str, context_generation: int) -> tuple[str, int]:
    if not isinstance(context_key, str) or not context_key.strip() or "\x00" in context_key:
        raise ValueError("context_key must be nonempty text without NUL")
    if not isinstance(context_generation, int) or isinstance(context_generation, bool) or context_generation < 1:
        raise ValueError("context_generation must be a positive integer")
    return context_key, context_generation


def _source_order(value: float) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) or value < 0:
        raise ValueError("source_order must be a finite nonnegative number")
    return value


def _body(text: str, limit: int | None = None) -> str:
    if not isinstance(text, str) or "\x00" in text:
        raise ValueError("memory body must be text without NUL characters")
    text = unicodedata.normalize("NFC", text.replace("\r\n", "\n").replace("\r", "\n"))
    normalized = "\n".join(line.rstrip() for line in text.splitlines()).strip("\n")
    if limit is not None and len(normalized) > limit:
        raise ValueError(f"memory body must be at most {limit} characters")
    return normalized


def _source_content(task_id: str, title: str, body: str, topics, sources, *, body_max_chars: int) -> dict[str, Any]:
    if not isinstance(title, str) or not title.strip() or len(title) > 512 or any(c in title for c in "\r\n\x00"):
        raise ValueError("title must be nonempty single-line text of at most 512 characters")
    topics = _strings(topics, "topics", casefold=True)
    if len(topics) > 32 or any(len(topic) > 128 for topic in topics):
        raise ValueError("topics must contain at most 32 values of at most 128 characters")
    return {
        "title": unicodedata.normalize("NFC", title).strip(),
        "body": _body(body, body_max_chars),
        "topics": topics,
        "sources": tuple(sorted(set(_strings(sources, "sources")) | {f"task:{task_id}"})),
    }


def _task_id(task_id: str) -> str:
    if (
        not isinstance(task_id, str)
        or not task_id.strip()
        or len(task_id) > 1024
        or any(c in task_id for c in "\r\n\x00")
    ):
        raise ValueError("task_id must be nonempty single-line text of at most 1024 characters")
    return task_id


def _input_digest(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 256 or "\x00" in value:
        raise ValueError("input_digest must be nonempty text of at most 256 characters")
    return value


def _serialize(record: MemorySourceCheckpoint | KnowledgeBatch) -> bytes:
    if isinstance(record, KnowledgeBatch):
        return _json(
            {
                "id": record.id,
                "context_key": record.context_key,
                "context_generation": record.context_generation,
                "source_revisions": record.source_revisions,
                "updated_at": record.updated_at,
                "points": [point.model_dump() for point in record.points],
            }
        )
    data = asdict(record)
    for name in ("domain", "revision", "body"):
        data.pop(name)
    if record.compacting is None:
        data.pop("compacting")
    data["kind"] = "source"
    return ("---\n" + json.dumps(data, ensure_ascii=False, indent=2) + "\n---\n\n" + record.body + "\n").encode()


_Record = TypeVar("_Record", MemorySourceCheckpoint, KnowledgeBatch)


def _with_revision(record: _Record) -> _Record:
    return replace(record, revision=hashlib.sha256(_serialize(record)).hexdigest())


def _published(checkpoint: MemorySourceCheckpoint) -> MemorySource:
    return MemorySource(**{field.name: getattr(checkpoint, field.name) for field in fields(MemorySource)})


class MemoryService:
    """One rolling account and its knowledge per audience and context generation.

    A domain manifest points to immutable objects. Source progress and
    its draft body commit together; only complete accounts enter recall. The
    last complete account stays visible while new evidence is being extracted.
    A completed empty account is retained as a receipt, but never recalled.
    """

    def __init__(self, root: Path, *, source_body_max_chars: int = SOURCE_BODY_MAX_CHARS):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.source_body_max_chars = source_body_max_chars

    def _directory(self, domain: str) -> Path:
        return self.root / hashlib.sha256(domain.encode()).hexdigest()

    def list_domains(self) -> tuple[str, ...]:
        """List the audiences present in committed memory manifests."""
        return tuple(sorted(json.loads(path.read_text())["domain"] for path in self.root.glob("*/manifest.json")))

    def validate_format(self) -> None:
        for domain in self.list_domains():
            with self._locked(domain) as directory:
                self._manifest(directory, domain)

    @contextlib.contextmanager
    def _locked(self, domain: str, *, write: bool = False) -> Generator[Path]:
        directory = self._directory(domain)
        if write:
            directory.mkdir(mode=0o700, exist_ok=True)
        elif not (directory / "lock").exists():
            yield directory
            return
        with (directory / "lock").open("a+b") as lock:
            Path(lock.name).chmod(0o600)
            fcntl.flock(lock, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
            try:
                yield directory
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    @staticmethod
    def _write_domain(access: MemoryAccess) -> str:
        if access.write_domain is None:
            raise MemoryDenied("this task has no memory contribution domain")
        return access.write_domain

    @staticmethod
    def _manifest(directory: Path, domain: str) -> dict[str, Any]:
        path = directory / "manifest.json"
        if not path.exists():
            return {
                "version": MEMORY_FORMAT,
                "domain": domain,
                "sources": {},
                "drafts": {},
                "knowledge": {},
                "aliases": {},
            }
        manifest = json.loads(path.read_text())
        if manifest.get("version") != MEMORY_FORMAT or manifest["domain"] != domain:
            raise ValueError(f"Unsupported memory manifest in {directory}. Migrate it before starting the service.")
        return manifest

    @staticmethod
    def _object(directory: Path, filename: str) -> tuple[dict[str, Any], str, str]:
        raw = (directory / "objects" / filename).read_bytes()
        header, body = raw.decode().removeprefix("---\n").split("\n---\n\n", 1)
        return json.loads(header), body.removesuffix("\n"), hashlib.sha256(raw).hexdigest()

    def _checkpoint(self, directory: Path, domain: str, filename: str) -> MemorySourceCheckpoint:
        data, body, revision = self._object(directory, filename)
        if data.pop("kind") != "source":
            raise ValueError("memory source references a non-source object")
        for name in ("topics", "sources"):
            data[name] = tuple(data[name])
        return MemorySourceCheckpoint(domain=domain, body=body, revision=revision, **data)

    def _sources(
        self, directory: Path, domain: str, manifest, *, include_empty: bool = False
    ) -> tuple[MemorySource, ...]:
        checkpoints = [self._checkpoint(directory, domain, filename) for filename in manifest["sources"].values()]
        return tuple(
            sorted(
                (_published(source) for source in checkpoints if source.complete and (include_empty or source.body)),
                key=lambda source: (source.source_order, source.task_id),
            )
        )

    @staticmethod
    def _batch(directory: Path, domain: str, filename: str, revisions: dict[str, str]) -> KnowledgeBatch:
        raw = (directory / "objects" / filename).read_bytes()
        data = json.loads(raw)
        data["points"] = tuple(KnowledgePoint.model_validate(item) for item in data["points"])
        return KnowledgeBatch(
            domain=domain, revision=hashlib.sha256(raw).hexdigest(), stale=data["source_revisions"] != revisions, **data
        )

    def list_sources(self, access: MemoryAccess, *, include_empty: bool = False) -> list[MemorySource]:
        result = []
        for domain in access.read_domains:
            with self._locked(domain) as directory:
                result.extend(
                    self._sources(directory, domain, self._manifest(directory, domain), include_empty=include_empty)
                )
        return sorted(result, key=lambda source: (source.title.casefold(), source.id))

    def read(self, access: MemoryAccess, source_id: str) -> MemorySource:
        if isinstance(source_id, str) and _ID.fullmatch(source_id):
            for domain in access.read_domains:
                with self._locked(domain) as directory:
                    manifest = self._manifest(directory, domain)
                    identity = manifest["aliases"].get(source_id, source_id)
                    filename = manifest["sources"].get(identity)
                    if filename:
                        source = self._checkpoint(directory, domain, filename)
                        if source.complete and source.body:
                            return _published(source)
        raise MemoryNotFound("memory source not found")

    def search(
        self, access: MemoryAccess, query: str, *, topics: Sequence[str] = (), limit: int = 10, offset: int = 0
    ) -> list[MemorySource]:
        if not isinstance(query, str) or len(query) > 8192:
            raise ValueError("query must be text of at most 8192 characters")
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        required_topics = set(_strings(topics, "topics", casefold=True))
        sources = [source for source in self.list_sources(access) if required_topics.issubset(source.topics)]
        if not query.strip():
            return sources[offset : offset + limit]

        # Exact context/task lookup also resolves older tasks in a rolling account.
        # Provenance must not inflate document length or keyword frequency.
        identity = unicodedata.normalize("NFC", query).strip().casefold()
        exact = [
            source
            for source in sources
            if identity == source.context_key.casefold()
            or any(
                identity == reference.removeprefix("task:").casefold()
                for reference in source.sources
                if reference.startswith("task:")
            )
        ]
        if exact:
            return exact[offset : offset + limit]

        scores = bm25_scores(
            set(tokenize(query)),
            [
                (
                    (source.context_key, 4.0),
                    (source.title, 4.0),
                    (" ".join(source.topics), 5.0),
                    (source.body, 1.0),
                )
                for source in sources
            ],
            prefix=True,
        )
        matches = [(score, source) for score, source in zip(scores, sources, strict=True) if score > 0]
        matches.sort(key=lambda item: (-item[0], item[1].title.casefold(), item[1].id))
        return [source for _, source in matches[offset : offset + limit]]

    def record_participation(
        self, access: MemoryAccess, context_key: str, observations: Sequence[Participation], *, author: str = ""
    ) -> None:
        """Merge original provider records under the audience lock, independently of agent turns."""
        domain = self._write_domain(access)
        if not observations:
            return
        with self._locked(domain, write=True) as directory:
            if not (directory / "manifest.json").exists():
                self._atomic_write(directory / "manifest.json", _json(self._manifest(directory, domain)))
            repo = observations[0].repository.casefold()
            folder = directory / "participation" / hashlib.sha256(repo.encode()).hexdigest()
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            path = folder / (hashlib.sha256(context_key.encode()).hexdigest() + ".json")
            data: dict[str, Any] = (
                json.loads(path.read_bytes()) if path.exists() else {"context": context_key, "entries": {}}
            )
            entries = data["entries"]
            changed = bool(author and author != data.get("author"))
            if changed:
                data["author"] = author
            for item in observations:
                if item.repository.casefold() != repo:
                    raise ValueError("participation for one context must belong to one repository")
                previous = entries.get(item.url)
                if previous and previous["observed_at"] > item.observed_at:
                    continue
                value = asdict(item)
                if previous != value:
                    entries[item.url] = value
                    changed = True
            if changed:
                self._atomic_write(path, _json(data))

    def remove_participation(self, access: MemoryAccess, context_key: str, repository: str, url: str) -> None:
        with self._locked(self._write_domain(access), write=True) as directory:
            path = (
                directory
                / "participation"
                / hashlib.sha256(repository.casefold().encode()).hexdigest()
                / (hashlib.sha256(context_key.encode()).hexdigest() + ".json")
            )
            if path.exists():
                data = json.loads(path.read_bytes())
                if data["entries"].pop(url, None):
                    self._atomic_write(path, _json(data))

    @staticmethod
    def _reviewer_inputs(directory: Path, domain: str, repository: str | None) -> list[ReviewerInput]:
        folder = directory / "participation"
        files = (
            folder.glob("*/*.json")
            if repository is None
            else (folder / hashlib.sha256(repository.casefold().encode()).hexdigest()).glob("*.json")
        )
        groups: dict[tuple[str, str], list[Observation]] = {}
        names = {}
        for path in sorted(files):
            data = json.loads(path.read_bytes())
            author = data.get("author")
            if not author:
                continue
            for entry in data["entries"].values():
                key = (entry["repository"].casefold(), entry["actor"].casefold())
                if (
                    not entry["detail"].strip()
                    or entry["role"] in {"dismissed", "pending"}
                    or key[1] == author.casefold()
                ):
                    continue
                groups.setdefault(key, []).append(
                    Observation(data["context"], entry["path"], entry["observed_at"], entry["url"], entry["detail"])
                )
                names[key] = (entry["repository"], entry["actor"])
        result = []
        for key, items in groups.items():
            repo, actor = names[key]
            items.sort(key=lambda item: (item.observed_at, item.url))
            source = ReviewerInput(domain, repo, actor, tuple(items), None)
            path = directory / "reviewers" / (source.key + ".json")
            if path.exists():
                source = replace(source, previous=ProfileRecord.model_validate_json(path.read_bytes()))
            result.append(source)
        return result

    def reviewer_inputs(self, access: MemoryAccess, repository: str | None = None) -> list[ReviewerInput]:
        result = []
        for domain in access.read_domains:
            with self._locked(domain) as directory:
                result.extend(self._reviewer_inputs(directory, domain, repository))
        return result

    def reviewer_profiles(self, access: MemoryAccess, repository: str | None = None) -> list[ReviewerProfile]:
        return [profile for source in self.reviewer_inputs(access, repository) if (profile := source.profile())]

    def publish_reviewer(self, access: MemoryAccess, source: ReviewerInput, record: ProfileRecord) -> None:
        domain = self._write_domain(access)
        if domain != source.domain or record.inputs != source.inputs:
            raise ValueError("review profile requires its original evidence")
        record.draft.check(set(range(1, len(record.inputs) + 1)))
        with self._locked(domain, write=True) as directory:
            current = next(
                (s for s in self._reviewer_inputs(directory, domain, source.repository) if s.key == source.key), None
            )
            if current != source:
                raise MemoryConflict("reviewer evidence or profile changed during extraction")
            folder = directory / "reviewers"
            folder.mkdir(mode=0o700, exist_ok=True)
            self._atomic_write(folder / (source.key + ".json"), record.model_dump_json().encode())

    def find_participants(
        self, access: MemoryAccess, repository: str, query: str, *, limit: int = 5
    ) -> list[dict[str, Any]]:
        """Rank original contributions and the technical topics of their published context."""
        observed = []
        repo_id = hashlib.sha256(repository.casefold().encode()).hexdigest()
        for domain in access.read_domains:
            with self._locked(domain) as directory:
                folder = directory / "participation" / repo_id
                if not folder.exists():
                    continue
                sources = {
                    s.context_key: s for s in self._sources(directory, domain, self._manifest(directory, domain))
                }
                for path in sorted(folder.glob("*.json")):
                    data = json.loads(path.read_bytes())
                    context = data["context"]
                    source = sources.get(context)
                    title, topics = (source.title, source.topics) if source else (context, ())
                    observed.extend((item, context, title, topics) for item in data["entries"].values())
        scores = bm25_scores(
            topic_terms(query),
            [
                ((item["path"], 5.0), (item["detail"], 3.0), (title, 1.0), (" ".join(topics), 1.0))
                for item, _, title, topics in observed
            ],
            prefix=True,
        )
        hits = sorted(
            zip(scores, observed, strict=True), key=lambda hit: (hit[0], hit[1][0]["observed_at"]), reverse=True
        )
        choices = {}
        for score, (item, context, _, topics) in hits:
            if score <= 0 or len(choices) >= limit:
                break
            choices.setdefault(
                item["actor"].casefold(), {**item, "detail": item["detail"][:500], "context": context, "topics": topics}
            )
        return list(choices.values())

    def knowledge_batches(self, access: MemoryAccess) -> list[KnowledgeBatch]:
        result = []
        for domain in access.read_domains:
            with self._locked(domain) as directory:
                manifest = self._manifest(directory, domain)
                revisions = {s.id: s.content_revision for s in self._sources(directory, domain, manifest)}
                for key, filename in manifest["knowledge"].items():
                    current = {key: revisions[key]} if key in revisions else {}
                    result.append(self._batch(directory, domain, filename, current))
        return result

    def describe(self, access: MemoryAccess) -> dict[str, Any]:
        sources = self.list_sources(access)
        domains = Counter(source.domain for source in sources)
        topics = Counter(topic for source in sources for topic in source.topics)
        return {
            "count": len(sources),
            "domains": [{"id": domain, "count": domains[domain]} for domain in access.read_domains],
            "topics": [{"name": topic, "count": count} for topic, count in sorted(topics.items())],
        }

    def source_state(
        self, access: MemoryAccess, context_key: str, context_generation: int = 1
    ) -> MemorySourceCheckpoint | None:
        return self._source_state(access, context_key, context_generation, include_draft=True)

    def published_source_state(
        self, access: MemoryAccess, context_key: str, context_generation: int = 1
    ) -> MemorySourceCheckpoint | None:
        return self._source_state(access, context_key, context_generation, include_draft=False)

    def _source_state(
        self, access: MemoryAccess, context_key: str, context_generation: int, *, include_draft: bool
    ) -> MemorySourceCheckpoint | None:
        domain = self._write_domain(access)
        context_key, context_generation = _context(context_key, context_generation)
        source_id = _source_id(domain, context_key, context_generation)
        with self._locked(domain) as directory:
            manifest = self._manifest(directory, domain)
            filename = manifest["drafts"].get(source_id) if include_draft else None
            filename = filename or manifest["sources"].get(source_id)
            return self._checkpoint(directory, domain, filename) if filename else None

    def checkpoint_source(
        self,
        access: MemoryAccess,
        task_id: str,
        *,
        input_digest: str,
        cursor: int,
        complete: bool,
        title: str,
        body: str,
        context_key: str | None = None,
        context_generation: int = 1,
        source_order: float = 0,
        topics: Sequence[str] = (),
        sources: Sequence[str] = (),
        expected_revision: str | None = None,
        completed_task_digests: dict[str, str] | None = None,
        compacting: bool | None = None,
    ) -> MemorySourceCheckpoint:
        domain = self._write_domain(access)
        task_id = _task_id(task_id)
        context_key, context_generation = _context(task_id if context_key is None else context_key, context_generation)
        input_digest = _input_digest(input_digest)
        if not isinstance(cursor, int) or isinstance(cursor, bool) or cursor < 0:
            raise ValueError("cursor must be a nonnegative integer")
        if not isinstance(complete, bool):
            raise ValueError("complete must be a boolean")
        content: dict[str, Any] = {
            **_source_content(task_id, title, body, topics, sources, body_max_chars=self.source_body_max_chars),
            "input_digest": input_digest,
            "cursor": cursor,
            "complete": complete,
            "context_key": context_key,
            "context_generation": context_generation,
            "source_order": _source_order(source_order),
            "compacting": None if complete else compacting,
        }
        source_id = _source_id(domain, context_key, context_generation)
        with self._locked(domain, write=True) as directory:
            manifest = self._manifest(directory, domain)
            filename = manifest["drafts"].get(source_id) or manifest["sources"].get(source_id)
            previous = self._checkpoint(directory, domain, filename) if filename else None
            published_filename = manifest["sources"].get(source_id)
            published = self._checkpoint(directory, domain, published_filename) if published_filename else None
            content["source_order"] = max(
                content["source_order"],
                previous.source_order if previous else 0,
                published.source_order if published else 0,
            )
            content["sources"] = _strings(
                (
                    *content["sources"],
                    *(previous.sources if previous else ()),
                    *(published.sources if published else ()),
                ),
                "sources",
            )
            task_digests = dict(previous.task_digests) if previous else {}
            if complete:
                task_digests.update(
                    {_task_id(key): _input_digest(value) for key, value in (completed_task_digests or {}).items()}
                )
                task_digests[task_id] = input_digest
            else:
                task_digests.pop(task_id, None)
            content["task_digests"] = task_digests
            if (
                previous
                and previous.task_id == task_id
                and all(getattr(previous, key) == value for key, value in content.items())
            ):
                return previous
            self._check_revision(previous, expected_revision)
            if previous:
                if not previous.complete and previous.task_id != task_id:
                    raise MemoryConflict("finish the pending source task before updating this context")
                if previous.task_digests.get(task_id) == input_digest:
                    raise MemoryConflict("source task input is already complete")
                if previous.task_id == task_id and previous.input_digest == input_digest and cursor <= previous.cursor:
                    raise MemoryConflict("source input is already complete or its checkpoint did not advance")
            checkpoint = _with_revision(
                MemorySourceCheckpoint(
                    id=source_id,
                    domain=domain,
                    task_id=task_id,
                    revision="",
                    updated_at=datetime.now(UTC).isoformat(),
                    **content,
                )
            )
            filename = self._save_object(directory, checkpoint)
            if complete:
                manifest["sources"][source_id] = filename
                manifest["drafts"].pop(source_id, None)
            else:
                manifest["drafts"][source_id] = filename
            self._commit(directory, manifest)
            return checkpoint

    def publish_rebuilt_context(
        self,
        access: MemoryAccess,
        source: MemorySourceCheckpoint,
        knowledge: KnowledgeBatch,
        *,
        expected_source_revision: str | None,
        expected_knowledge_revision: str | None,
    ) -> None:
        """Commit a fresh account and its conclusions in one manifest revision."""
        domain = self._write_domain(access)
        if source.domain != domain or knowledge.domain != domain or not source.complete:
            raise ValueError("rebuilt memory must be complete and in the maintenance audience")
        if source.id != knowledge.id or knowledge.source_revisions != (
            {source.id: source.content_revision} if source.body else {}
        ):
            raise MemoryConflict("rebuilt knowledge does not match its source")
        with self._locked(domain, write=True) as directory:
            manifest = self._manifest(directory, domain)
            filename = manifest["drafts"].get(source.id) or manifest["sources"].get(source.id)
            previous = self._checkpoint(directory, domain, filename) if filename else None
            snapshot = self._snapshot(directory, manifest, source.context_key, source.context_generation)
            if previous == source and snapshot.knowledge == knowledge:
                return
            self._check_revision(previous, expected_source_revision)
            self._check_revision(snapshot.knowledge, expected_knowledge_revision)
            manifest["sources"][source.id] = self._save_object(directory, source)
            manifest["knowledge"][source.id] = self._save_object(directory, knowledge)
            manifest["drafts"].pop(source.id, None)
            self._commit(directory, manifest)

    def _snapshot(self, directory: Path, manifest: dict, key: str, generation: int) -> MemorySnapshot:
        domain = manifest["domain"]
        identity = _source_id(domain, key, generation)
        filename = manifest["sources"].get(identity)
        source = self._checkpoint(directory, domain, filename) if filename else None
        sources = (_published(source),) if source and source.complete and source.body else ()
        filename = manifest["knowledge"].get(identity)
        revisions = {item.id: item.content_revision for item in sources}
        batch = self._batch(directory, domain, filename, revisions) if filename else None
        return MemorySnapshot(domain, key, generation, sources, batch)

    def snapshot_context(self, access: MemoryAccess, context_key: str, context_generation: int) -> MemorySnapshot:
        domain = self._write_domain(access)
        with self._locked(domain) as directory:
            return self._snapshot(
                directory, self._manifest(directory, domain), *_context(context_key, context_generation)
            )

    def publish_knowledge(
        self, access: MemoryAccess, snapshot: MemorySnapshot, points: Sequence[KnowledgePoint]
    ) -> KnowledgeBatch:
        domain = self._write_domain(access)
        key, generation = _context(snapshot.context_key, snapshot.context_generation)
        identity = _source_id(domain, key, generation)
        if domain != snapshot.domain or (points and not snapshot.sources):
            raise ValueError("knowledge requires authorized evidence")
        KnowledgeOutput(items=list(points))
        with self._locked(domain, write=True) as directory:
            manifest = self._manifest(directory, domain)
            current = self._snapshot(directory, manifest, key, generation)
            if current.source_revisions != snapshot.source_revisions:
                raise MemoryConflict("knowledge sources changed; read a fresh context snapshot")
            prior = current.knowledge
            if prior and not prior.stale and prior.points == tuple(points):
                return prior
            self._check_revision(prior, snapshot.knowledge.revision if snapshot.knowledge else None)
            batch = _with_revision(
                KnowledgeBatch(
                    id=identity,
                    domain=domain,
                    context_key=key,
                    context_generation=generation,
                    points=tuple(points),
                    source_revisions=current.source_revisions,
                    revision="",
                    updated_at=datetime.now(UTC).isoformat(),
                )
            )
            manifest["knowledge"][identity] = self._save_object(directory, batch)
            self._commit(directory, manifest)
            return batch

    @staticmethod
    def _check_revision(previous, expected_revision: str | None) -> None:
        current = previous.revision if previous else None
        if expected_revision != current:
            raise MemoryConflict("memory changed; read its current revision")

    @staticmethod
    def _atomic_write(path: Path, content: bytes) -> None:
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".pending-", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(path)
            descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _save_object(self, directory: Path, record: MemorySourceCheckpoint | KnowledgeBatch) -> str:
        objects = directory / "objects"
        objects.mkdir(exist_ok=True, mode=0o700)
        ext = "md" if isinstance(record, MemorySourceCheckpoint) else "json"
        filename = f"{record.id}-{record.revision}.{ext}"
        path = objects / filename
        if not path.exists():
            self._atomic_write(path, _serialize(record))
        return filename

    def _commit(self, directory: Path, manifest) -> None:
        self._atomic_write(directory / "manifest.json", _json(manifest))
        # The manifest is the commit boundary. Garbage collection cannot turn a
        # successful publication into a failed job or make orphan files visible.
        live = (
            set(manifest["sources"].values()) | set(manifest["drafts"].values()) | set(manifest["knowledge"].values())
        )
        try:
            for path in (directory / "objects").iterdir():
                if path.name not in live:
                    path.unlink()
        except OSError:
            logger.warning("Memory committed, but obsolete object cleanup failed", exc_info=True)
