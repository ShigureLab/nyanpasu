from __future__ import annotations

import os
import sqlite3
import stat
from bisect import bisect_right
from collections import defaultdict
from dataclasses import asdict, dataclass, replace
from heapq import nlargest
from pathlib import Path
from time import monotonic, time
from typing import TYPE_CHECKING, NamedTuple

import anyio.to_thread as to_thread
from anyio import Lock

from nyanpasu.environment import HOME_KEY, agy_home, claude_projects, codex_home, process_env
from nyanpasu.redaction import redact
from nyanpasu.transcript.agy import transcript_path as agy_transcript_path
from nyanpasu.transcript.codex import zstd
from nyanpasu.transcript.history import session_key
from nyanpasu.transcript.models import (
    ModelUsageByAgent,
    ModelUsageByModel,
    ModelUsageBySession,
    ModelUsageCost,
    ModelUsageCostBucket,
    ModelUsagePeriods,
    ModelUsageSnapshot,
    ModelUsageTotals,
    ModelUsageWindow,
    ProfileCall,
)
from nyanpasu.transcript.pricing import estimate_api_cost
from nyanpasu.transcript.usage_cache import LogKey, Signature, read_log, read_snapshot, usage_cache, write_snapshot
from nyanpasu.transcript.usage_logs import (
    agy_calls as agy_calls,
    claude_calls as claude_calls,
    codex_calls as codex_calls,
)

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator
    from os import stat_result

    from nyanpasu.config import NyanpasuConfig
    from nyanpasu.transcript.models import ProfileStream, SessionProfile
    from nyanpasu.transcript.queries import TranscriptReader
    from nyanpasu.transcript.usage_logs import Call

DAY = 86_400
SNAPSHOT_TTL = 30


@dataclass(slots=True)
class CostCounter:
    calls: int = 0
    priced_calls: int = 0
    cost_usd: float | None = None

    def add_cost(self, usage: ModelUsageCost | CostCounter, sign: int) -> None:
        self.calls += sign * usage.calls
        if usage.cost_usd is not None:
            self.priced_calls += sign * usage.priced_calls
            self.cost_usd = (self.cost_usd or 0.0) + sign * usage.cost_usd if self.priced_calls else None


@dataclass(slots=True)
class UsageCounter(CostCounter):
    """Accumulate in plain counters and construct API models only for the snapshot."""

    cached_calls: int = 0
    input_tokens: int = 0
    cached_input_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0

    def add(self, usage: ModelUsageTotals | UsageCounter, sign: int = 1) -> None:
        self.add_cost(usage, sign)
        self.cached_calls += sign * usage.cached_calls
        self.input_tokens += sign * usage.input_tokens
        self.cached_input_tokens += sign * usage.cached_input_tokens
        self.cache_write_tokens += sign * usage.cache_write_tokens
        self.output_tokens += sign * usage.output_tokens

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


@dataclass(frozen=True, slots=True)
class BoundSession:
    backend: str
    thread_id: str
    context_key: str
    linked: bool
    agent: str | None


@dataclass(slots=True)
class LogUsage:
    signature: Signature
    session: BoundSession
    all_time: UsageCounter
    latest_at: float
    recent: tuple[Call, ...]
    next_change: float = 0


class UsageWindow:
    def __init__(self, count: int, bucket_seconds: int):
        self.bucket_seconds = bucket_seconds
        self.duration = count * bucket_seconds
        self.cost_buckets = [CostCounter() for _ in range(count)]
        self.total = UsageCounter()
        self.agents: dict[str | None, UsageCounter] = defaultdict(UsageCounter)
        self.models: dict[tuple[str, str | None], UsageCounter] = defaultdict(UsageCounter)
        self.sessions: dict[BoundSession, UsageCounter] = {}

    def adjust(self, log: LogUsage, end: float, sign: int) -> float:
        """Add or remove one session, returning its next rolling bucket boundary."""
        start = end - self.duration
        next_change = float("inf")
        session = log.session
        totals = UsageCounter()
        for call in log.recent:
            if call.timestamp < start:
                continue
            if call.timestamp > end:
                next_change = min(next_change, call.timestamp)
                continue
            index = min(int((call.timestamp - start) / self.bucket_seconds), len(self.cost_buckets) - 1)
            self.cost_buckets[index].add_cost(call.tokens, sign)
            next_change = min(next_change, call.timestamp + self.duration - index * self.bucket_seconds)
            totals.add(call.tokens)
            model = session.backend, call.model
            self.models[model].add(call.tokens, sign)
            if not self.models[model].calls:
                del self.models[model]
        if totals.calls:
            self.total.add(totals, sign)
            agent = redact(session.agent)
            self.agents[agent].add(totals, sign)
            if not self.agents[agent].calls:
                del self.agents[agent]
            if sign > 0:
                self.sessions[session] = totals
            else:
                del self.sessions[session]
        return next_change

    def snapshot(self, end: float) -> ModelUsageWindow:
        start = end - self.duration
        return ModelUsageWindow(
            **asdict(self.total),
            cost_buckets=[
                ModelUsageCostBucket(
                    start_at=start + i * self.bucket_seconds,
                    end_at=start + (i + 1) * self.bucket_seconds,
                    **asdict(bucket),
                )
                for i, bucket in enumerate(self.cost_buckets)
            ],
            by_agent=[
                ModelUsageByAgent(**asdict(usage), agent=agent)
                for agent, usage in sorted(self.agents.items(), key=lambda item: -item[1].total_tokens)
            ],
            by_model=[
                ModelUsageByModel(**asdict(usage), backend=backend, model=model)
                for (backend, model), usage in sorted(self.models.items(), key=lambda item: -item[1].total_tokens)
            ],
            top_sessions=[
                ModelUsageBySession(
                    **asdict(usage),
                    backend=session.backend,
                    context_key=redact(session.context_key),
                    thread_id=session.thread_id,
                    session_id=session_key(session.backend, session.thread_id) if session.linked else None,
                )
                for session, usage in nlargest(20, self.sessions.items(), key=lambda item: item[1].total_tokens)
            ],
        )


def codex_rollouts(directory: Path | str) -> Iterator[os.DirEntry[str]]:
    # Retain directory entries for stat rather than building a Path for every archived file.
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    yield from codex_rollouts(entry.path)
                elif entry.name.startswith("rollout-") and entry.name.endswith((".jsonl", ".jsonl.zst")):
                    yield entry
    except OSError:
        return


def native_paths(root: Path, driver: str, sessions: Collection[str]) -> Iterator[tuple[str, Path | os.DirEntry[str]]]:
    if driver == "agy":
        for thread_id in sessions:
            try:
                path = agy_transcript_path(thread_id)
            except ValueError:
                continue
            yield thread_id, root / path
    elif driver == "claude-code":
        for path in (root / "projects").glob("*/*.jsonl"):
            yield path.stem, path
    else:
        for directory in ("sessions", "archived_sessions"):
            for entry in codex_rollouts(root / directory):
                yield entry.name.removesuffix(".zst").removesuffix(".jsonl")[-36:], entry


def native_logs(root: Path, driver: str, sessions: Collection[str]) -> dict[str, tuple[str, stat_result]]:
    logs: dict[str, tuple[str, stat_result]] = {}
    for thread_id, path in native_paths(root, driver, sessions):
        if thread_id not in sessions:
            continue
        try:
            info = path.stat(follow_symlinks=False)
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        previous = logs.get(thread_id)
        # Archiving can briefly expose two paths for the same session.
        if previous is None or (info.st_mtime_ns, path.name.endswith(".jsonl")) > (
            previous[1].st_mtime_ns,
            previous[0].endswith(".jsonl"),
        ):
            logs[thread_id] = os.fspath(path), info
    return logs


def _priced_calls(conn: sqlite3.Connection, key: LogKey, path: str, signature: Signature) -> Iterator[Call]:
    for call in read_log(conn, key, Path(path), signature):
        if (estimate := estimate_api_cost(call.provider, call.model, call.tokens)) is not None:
            call.tokens.cost_usd = estimate
            call.tokens.priced_calls = 1
        yield call


class _ProfileTurn(NamedTuple):
    stream: ProfileStream
    number: int
    turn_id: str
    start: float


def _attribute_calls(turns: list[_ProfileTurn], calls: Iterator[Call]) -> None:
    # Prefer a native ID. A late usage record can arrive after the next turn starts.
    by_id = {t.turn_id: t for t in turns}
    starts = [t.start for t in turns]
    for call in calls:
        if call.turn_id is not None:
            turn = by_id.get(call.turn_id)
            if turn is None:
                continue
        else:
            # Use time windows only for records without a native turn ID.
            index = bisect_right(starts, call.timestamp) - 1
            if index < 0:
                continue
            turn = turns[index]
            if call.timestamp > turn.stream.end or any(
                p.start <= call.timestamp < p.end and p.state not in {"running", "untracked"}
                for p in turn.stream.phases
            ):
                continue
        turn.stream.calls.append(ProfileCall(at=call.timestamp, turn=turn.number, **call.tokens.model_dump()))


class ModelUsageReader:
    """Incrementally project usage from the native logs bound to Nyanpasu tasks."""

    def __init__(self, config: NyanpasuConfig, reader: TranscriptReader):
        self.config = config
        self.reader = reader
        self._lock = Lock()
        self._cache_path = config.state_dir / "model-usage.sqlite3"
        self._logs: dict[LogKey, LogUsage] = {}
        self._windows = UsageWindow(24, 3600), UsageWindow(7, DAY), UsageWindow(30, DAY)
        self._as_of = 0.0
        self._snapshot: ModelUsageSnapshot | None = None
        self._expires_at: float | None = None

    def _source(self) -> str:
        # Do not restore a previous installation's session links after replacing the state DB.
        info = self.reader.db_path.stat()
        return f"{info.st_dev}:{info.st_ino}"

    def _restore(self) -> ModelUsageSnapshot | None:
        return read_snapshot(self._cache_path, self._source())

    def _preview(self, snapshot: ModelUsageSnapshot) -> ModelUsageSnapshot:
        # A restored result can be shown immediately but must be revalidated.
        stale = self._expires_at is None or monotonic() >= self._expires_at
        return snapshot.model_copy(update={"stale": stale})

    async def read(self, *, prefer_cached: bool = False) -> ModelUsageSnapshot:
        previous = self._snapshot
        if prefer_cached and previous is not None:
            return self._preview(previous)

        async with self._lock:
            if prefer_cached:
                if self._snapshot is None:
                    self._snapshot = await to_thread.run_sync(self._restore)
                if self._snapshot is not None:
                    return self._preview(self._snapshot)
            # A concurrent request may have completed the same scan while we waited.
            if self._snapshot is None or self._snapshot is previous or self._expires_at is None:
                self._snapshot = await to_thread.run_sync(self._read)
                self._expires_at = monotonic() + SNAPSHOT_TTL
            return self._snapshot

    def _sessions(self) -> dict[str, list[BoundSession]]:
        with self.reader.connect() as conn:
            rows = conn.execute("""
                WITH runs AS MATERIALIZED (
                    SELECT task_id,backend,thread_id,context_key,
                           CASE WHEN action='run' AND coalesced_into IS NULL
                                THEN coalesce(json_extract(task_json,'$.kind'),'default') END AS kind
                    FROM task_runs
                )
                SELECT binding.backend,binding.thread_id,min(r.context_key) AS context_key,
                       max(coalesce(r.thread_id=binding.thread_id AND r.backend=binding.backend,0)) AS linked,
                       CASE WHEN min(r.kind)=max(r.kind) THEN min(r.kind) END AS agent
                FROM (
                    SELECT task_id,backend,thread_id FROM runs WHERE thread_id IS NOT NULL
                    UNION ALL
                    SELECT task_id,backend,thread_id FROM task_turns
                ) binding JOIN runs r ON r.task_id=binding.task_id
                GROUP BY binding.backend,binding.thread_id ORDER BY linked DESC,binding.backend
            """).fetchall()
        sessions: dict[str, list[BoundSession]] = defaultdict(list)
        for row in rows:
            sessions[row["backend"]].append(
                BoundSession(row["backend"], row["thread_id"], row["context_key"], bool(row["linked"]), row["agent"])
            )
        return sessions

    def _native_source(self, name: str) -> tuple[Path, str] | None:
        configured = self.config.backends.get(name)
        if configured is None:
            return None
        driver = configured.driver
        try:
            env = process_env(
                configured.process, cwd=self.config.state_dir, backend=driver, only={"HOME", HOME_KEY[driver]}
            )
            if driver == "codex":
                root = codex_home(env)
            elif driver == "agy":
                root = agy_home(env)
            else:
                root = claude_projects(env).parent
            return root.resolve(), driver
        except (OSError, RuntimeError, ValueError):
            return None

    def add_profile_usage(self, profile: SessionProfile, bindings: list[sqlite3.Row]) -> None:
        """Read only logs bound to these turns, after releasing the scheduler snapshot."""
        streams = {s.task_id: s for s in profile.streams}
        sources = {name: self._native_source(name) for name in {row["backend"] for row in bindings}}
        groups: dict[tuple[Path, str], dict[str, list[_ProfileTurn]]] = defaultdict(lambda: defaultdict(list))
        numbers: dict[str, int] = defaultdict(int)
        for row in bindings:
            task = row["task_id"]
            numbers[task] += 1
            source = sources[row["backend"]]
            if source:
                groups[source][row["thread_id"]].append(
                    _ProfileTurn(streams[task], numbers[task], row["turn_id"], row["started_at"])
                )
        if not groups:
            return
        try:
            with usage_cache(self._cache_path) as conn:
                for (root, driver), sessions in groups.items():
                    for thread, (path, info) in native_logs(root, driver, sessions).items():
                        signature = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
                        try:
                            calls = _priced_calls(conn, (str(root), driver, thread), path, signature)
                            _attribute_calls(sessions[thread], calls)
                        except (OSError, EOFError, ValueError, zstd.ZstdError):
                            continue
        except (OSError, sqlite3.Error):
            # The timeline remains usable when the disposable usage index is unavailable.
            return

    def _read_log(
        self,
        conn: sqlite3.Connection,
        key: LogKey,
        session: BoundSession,
        path: str,
        info: stat_result,
        now: float,
    ) -> LogUsage:
        signature = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
        cached = self._logs.get(key)
        if cached is not None and cached.signature == signature and now >= self._as_of:
            return cached if cached.session == session else replace(cached, session=session)
        total, latest, recent = UsageCounter(), 0.0, []
        for call in _priced_calls(conn, key, path, signature):
            total.add(call.tokens)
            latest = max(latest, call.timestamp)
            if call.timestamp >= now - 30 * DAY:
                recent.append(replace(call, model=redact(call.model)))
        return LogUsage(signature, session, total, latest, tuple(recent))

    def _read(self) -> ModelUsageSnapshot:
        with usage_cache(self._cache_path) as conn:
            result = self._refresh(conn)
            write_snapshot(conn, self._source(), result)
            return result

    def _refresh(self, conn: sqlite3.Connection) -> ModelUsageSnapshot:
        now = time()
        unavailable = 0
        sources: dict[tuple[Path, str], dict[str, BoundSession]] = defaultdict(dict)
        for name, sessions in self._sessions().items():
            source = self._native_source(name)
            if source is None:
                unavailable += len(sessions)
                continue
            group = sources[source]
            for session in sessions:
                existing = group.get(session.thread_id)
                if existing is None or (session.linked and not existing.linked):
                    group[session.thread_id] = session

        logs: dict[LogKey, LogUsage] = {}
        all_time = UsageCounter()
        latest = 0.0
        for (root, driver), sessions in sources.items():
            files = native_logs(root, driver, sessions)
            unavailable += len(sessions) - len(files)
            for thread_id, (path, info) in files.items():
                key = (str(root), driver, thread_id)
                try:
                    log = self._read_log(conn, key, sessions[thread_id], path, info, now)
                except (OSError, EOFError, ValueError, zstd.ZstdError):
                    unavailable += 1
                    continue
                logs[key] = log
                latest = max(latest, log.latest_at)
                all_time.add(log.all_time)

        known = self._logs.keys() if self._as_of else set(conn.execute("SELECT root,driver,thread FROM logs"))
        conn.executemany("DELETE FROM logs WHERE root=? AND driver=? AND thread=?", known - logs.keys())
        # Only changed sessions and calls crossing a rolling boundary affect the windows.
        for key, old in self._logs.items():
            if logs.get(key) is not old or now >= old.next_change:
                for window in self._windows:
                    window.adjust(old, self._as_of, -1)
        for key, log in logs.items():
            if self._logs.get(key) is not log or now >= log.next_change:
                if log.next_change:
                    log.recent = tuple(call for call in log.recent if call.timestamp >= now - 30 * DAY)
                log.next_change = min(window.adjust(log, now, 1) for window in self._windows)
        self._logs, self._as_of = logs, now
        day, week, month = self._windows
        return ModelUsageSnapshot(
            periods=ModelUsagePeriods(
                last_24h=day.snapshot(now),
                last_7d=week.snapshot(now),
                last_30d=month.snapshot(now),
                all_time=ModelUsageTotals(**asdict(all_time)),
            ),
            latest_at=latest or None,
            unavailable_sessions=unavailable,
        )
