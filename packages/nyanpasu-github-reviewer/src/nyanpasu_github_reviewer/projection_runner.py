"""Compare a pinned PR with a maintainer's projection bundle outside the PR checkout."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import re
import subprocess
import tempfile
from collections import defaultdict
from fnmatch import fnmatchcase
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote, unquote

from nyanpasu_github_reviewer.models import PYTHON_GRAPHS

if TYPE_CHECKING:
    from nyanpasu.config import NyanpasuConfig
    from nyanpasu_github_reviewer.models import Projection, RepoProjections


# Bump when the derived board facts or frame encoding changes.
CACHE_VERSION = 4


def _run(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(args, cwd=cwd, text=True, capture_output=True, timeout=300)
    if proc.returncode:
        raise ValueError(f"{args[0]} {args[1]}: {proc.stderr.strip()[-1200:]}")
    return proc.stdout


def _render(checkout: Path, comparison: Path, output: Path, *, python_graph: bool = False) -> None:
    frames = output.parent / "frames"
    # Focused Python components have their own caption. Skip the renderer's module-count footer.
    width, height, fps = (1000, 360, 5) if python_graph else (900, 470, 10)
    _run(
        [
            "projections",
            "show",
            "--from",
            str(comparison),
            "--projections",
            ".github/projections",
            "--frames",
            str(frames),
            "--fps",
            str(fps),
            "--focus",
            "all",
            "--frame",
            "none" if python_graph else "card",
            "--width",
            str(width),
            "--height",
            str(height),
            "--fit",
        ],
        checkout,
    )
    manifest = json.loads((frames / "frames.json").read_text())["frames"]
    playlist = []
    for frame in manifest:
        if not re.fullmatch(r"[0-9]+\.png", frame["file"]):
            raise ValueError("unexpected Projections frame filename")
        duration = round(frame["durationMs"])
        playlist.extend([f"file {frame['file']}", "option framerate 1000", f"duration {duration / 1000:.3f}"])
    (frames / "frames.txt").write_text("\n".join(playlist) + "\n")
    _run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            "frames.txt",
            "-vf",
            "format=rgba",
            "-fps_mode",
            "vfr",
            "-plays",
            "0",
            "-final_delay",
            f"{round(manifest[-1]['durationMs'])}/1000",
            "-f",
            "apng",
            str(output),
        ],
        frames,
    )


def render_diagram(comparison: Path) -> Path:
    """Render a selected comparison once, using the same trusted bundle as extraction."""
    image = comparison.with_suffix(".png")
    with comparison.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not image.exists():
            with tempfile.TemporaryDirectory(dir=comparison.parent) as tmp:
                output = Path(tmp) / image.name
                _render(comparison.parent, comparison, output, python_graph=comparison.name != "comparison.json")
                output.replace(image)
    return image


def _field_changes(before: dict | None, after: dict | None) -> str:
    def display(fields: dict, key: str) -> str:
        return json.dumps(fields[key], sort_keys=True, ensure_ascii=False) if key in fields else "未声明"

    if before is None or after is None:
        fields = before or after or {}
        return "，".join(f"{key}={display(fields, key)}" for key in sorted(fields))
    changes = []
    for key in sorted(before.keys() | after.keys()):
        old, new = display(before, key), display(after, key)
        if old != new:
            changes.append(f"{key} {old} → {new}")
    return "，".join(changes)


def _interface_entries(changes: list, sides: dict, projection: Projection, repo: str, inventory: dict) -> dict:
    changed = {key for c in changes if c["collection"] == "entities" for side in sides for key in c[side]}
    declarations = {}
    changed_labels = set()
    for side, entities in sides.items():
        public = {}
        for key, item in entities.items():
            if projection.entity_kinds and item["kind"] not in projection.entity_kinds:
                continue
            label = item["label"]
            if label in public:
                raise ValueError(f"interface labels must be unique within {projection.id}: {label}")
            public[label] = item
            if key in changed:
                changed_labels.add(label)
        declarations[side] = public

    entries = {}
    before, after = declarations["before"], declarations["after"]
    for label in sorted(changed_labels):
        old, new = before.get(label), after.get(label)
        fields = _field_changes(old.get("data", {}) if old else None, new.get("data", {}) if new else None)
        if old and new and not fields:
            continue
        registration = projection.section in ("cli", "env")
        if new is None:
            action = "注册项移除" if registration else "移除声明"
        elif old is None:
            action = "新增注册项" if registration else "新增声明"
        else:
            action = "声明改变"
        description = f"{action}（{fields}）" if fields else action
        if projection.section == "cli" and new is None:
            description += "。此处仅比较静态声明，运行时注入的选项未计入。"
        item = after[label] if new else before[label]
        source = next((e for e in item.get("evidence", []) if e.get("source")), None)
        if source is None:
            raise ValueError(f"missing source evidence for {projection.id}: {label}")
        sha = inventory["head_sha" if new else "merge_base_sha"]
        url = f"https://github.com/{repo}/blob/{sha}/{quote(source['source'])}"
        if line := source.get("location", {}).get("line"):
            url += f"#L{line}"
        entries[label] = {"change": description, "url": url}
    return entries


def _facts(document: dict, projection: Projection, repo: str, inventory: dict) -> dict:
    changes = [change for change in document["comparison"]["changes"] if change["status"] != "unchanged"]
    if not changes:
        return {"status": "empty"}
    sides = {
        side: {item["id"]: item for item in document[side]["extraction"]["entities"]} for side in ("before", "after")
    }
    result = {"status": "changed", "changes": len(changes), "steps": len(document["comparison"]["steps"])}
    if projection.section != "architecture":
        entries = _interface_entries(changes, sides, projection, repo, inventory)
        return {**result, "changes": len(entries), "entries": entries} if entries else {"status": "empty"}

    # Prefer the changed paths when both a node and its incident edges changed.
    edges = {side: {edge["id"]: edge for edge in document[side]["extraction"]["relationships"]} for side in sides}
    relations = [change for change in changes if change["collection"] == "relationships"]
    descriptions = []
    for change in (relations or changes)[:4]:
        labels = []
        for side in sides:
            for identity in change[side]:
                if relations:
                    edge = edges[side][identity]
                    label = f"{sides[side][edge['from']]['label']} → {sides[side][edge['to']]['label']}"
                else:
                    label = sides[side][identity]["label"]
                if label not in labels:
                    labels.append(label)
        action = {"added": "新增", "removed": "移除", "modified": "修改"}.get(change["status"], change["status"])
        descriptions.append(f"{action} {' / '.join(labels)}")
    summary = document["after"]["projection"]["title"] + "：" + "，".join(descriptions) + "。"
    result["candidates"] = {projection.id: {"summary": summary, "diagram": "comparison.json"}}
    return result


def _python_bundle(settings: RepoProjections, projection: Projection) -> dict[str, tuple[bytes, int]]:
    if projection.section != "architecture":
        raise ValueError(f"{projection.id} requires the architecture section")
    script = ".github/projections/python_graph.py"
    definition = {
        "id": projection.id,
        "title": PYTHON_GRAPHS[projection.id],
        "extractor": {"sources": [script], "access": "files", "command": ["python3", script]},
        "inputs": {
            "graph": projection.id,
            "paths": projection.paths,
            "roots": settings.python_roots,
            "ignore": settings.python_ignore,
        },
        "renderer": "graph",
    }
    return {
        f"{projection.id}.json": (json.dumps(definition).encode(), 0o644),
        "python_graph.py": (Path(__file__).with_name("python_graph.py").read_bytes(), 0o644),
    }


def _changed_components(document: dict):
    """Group changed relationships across both revisions, including removed links."""
    sides = {side: document[side]["extraction"] for side in ("before", "after")}
    edges = {side: {edge["id"]: edge for edge in graph["relationships"]} for side, graph in sides.items()}
    adjacent = defaultdict(set)
    changes = defaultdict(list)
    for change in document["comparison"]["changes"]:
        if change["collection"] != "relationships" or change["status"] == "unchanged":
            continue
        for side, verb in (("before", "移除"), ("after", "新增")):
            for key in change[side]:
                edge = edges[side][key]
                source, target = edge["from"], edge["to"]
                adjacent[source].add(target)
                adjacent[target].add(source)
                changes[source].append((verb, edge["kind"], target))
    for root in sorted(adjacent):
        if root not in adjacent:
            continue
        pending = [root]
        nodes = set()
        while pending:
            node = pending.pop()
            if node not in nodes:
                nodes.add(node)
                pending.extend(adjacent.pop(node))
        groups = defaultdict(list)
        for source in sorted(nodes):
            for change_key in changes.get(source, ()):
                groups[change_key].append(source)
        yield nodes, groups


def _python_candidates(checkout: Path, name: str, document: dict, product: Path) -> dict:
    candidates = {}
    count = 0
    for nodes, groups in _changed_components(document):
        count += sum(map(len, groups.values()))
        # A previous selection must never silently point at a different component.
        digest = hashlib.sha256(json.dumps(sorted(groups.items())).encode()).hexdigest()[:10]
        key = f"{name}-{digest}"
        candidate = {"summary": _python_summary(groups)}
        candidates[key] = candidate
        preview = product / f"{key}.json"
        if 3 <= len(nodes) <= 8 and _python_preview(checkout, name, document, nodes, preview):
            candidate["diagram"] = preview.name
    if not candidates:
        return {"status": "empty"}
    return {"status": "changed", "changes": count, "candidates": candidates}


def _python_preview(checkout: Path, name: str, document: dict, nodes: set[str], preview: Path) -> bool:
    """Keep unchanged context inside the component. Bound the full animated layout."""
    args = ["projections", "compare", "-p", name, "--json"]
    links = set()
    for side in ("before", "after"):
        graph = document[side]["extraction"]
        edges = [e for e in graph["relationships"] if e["from"] in nodes and e["to"] in nodes]
        links.update(e["id"] for e in edges)
        if len(links) > 10:
            return False
        # Keep the nearest owner visible even when the renderer clips long qualified names.
        entities = [
            {**n, "kind": n["kind"].rsplit(".", 1)[-1]} if len(n["kind"]) > 24 else n
            for n in graph["entities"]
            if n["id"] in nodes
        ]
        path = checkout.parent / f"{side}.json"
        path.write_text(json.dumps({**graph, "entities": entities, "relationships": edges}))
        args.extend([f"--{side}-extraction", str(path)])
    preview.write_text(_run(args, checkout))
    return True


def _python_summary(groups: dict[tuple[str, str, str], list[str]]) -> str:
    labels = {"imports": ("模块", "依赖"), "calls": ("调用方", "调用"), "inherits": ("类", "继承关系")}
    descriptions = []
    for (verb, kind, target), sources in sorted(groups.items(), key=lambda item: -len(item[1]))[:3]:
        unit, relation = labels[kind]
        subject = f"{sources[0]} " if len(sources) == 1 else f"{len(sources)} 个{unit}"
        descriptions.append(f"{subject}{verb}了对 {target} 的{relation}")
    summary = "，".join(descriptions)
    if len(groups) > len(descriptions):
        summary += f" 等 {len(groups)} 组变更"
    return summary + "。"


def _compare(
    repo: str,
    source: Path,
    inventory: dict,
    projection: Projection,
    bundle: dict[str, tuple[bytes, int]],
    cache: Path,
    implementation: str,
    *,
    python_graph: bool,
) -> dict:
    base, head = inventory["merge_base_sha"], inventory["head_sha"]
    identity = [repo, base, head, projection.model_dump(mode="json"), implementation]
    key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    dest = cache / key
    if not dest.exists():
        cache.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=cache) as tmp:
            scratch = Path(tmp)
            checkout = scratch / "repo"
            # Only share immutable Git objects. The working tree contains trusted files exclusively.
            _run(["git", "clone", "--quiet", "--shared", "--no-checkout", str(source), str(checkout)], scratch)
            definitions = checkout / ".github/projections"
            for name, (content, mode) in bundle.items():
                path = definitions / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
                path.chmod(mode)
            product = scratch / "result"
            product.mkdir()
            args = [
                "projections",
                "compare",
                f"{base}..{head}",
                "-p",
                projection.id,
                "--definition-revision",
                "working-tree",
                "--json",
                "--no-cache",
                "--workspace",
                "none",
            ]
            if projection.trust or python_graph:
                args.append("--trust")
            raw = _run(args, checkout)
            comparison = product / "comparison.json"
            comparison.write_text(raw)
            document = json.loads(raw)
            if python_graph:
                facts = _python_candidates(checkout, projection.id, document, product)
            else:
                facts = _facts(document, projection, repo, inventory)
            if projection.section == "architecture" and facts["status"] == "changed":
                (checkout / ".github").rename(product / ".github")
            (product / "result.json").write_text(json.dumps(facts, ensure_ascii=False))
            try:
                product.rename(dest)
            except OSError as exc:
                if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                    raise
    return {**json.loads((dest / "result.json").read_text()), "comparison": str(dest / "comparison.json")}


def _trusted_files(directory: Path, source: Path, worktrees: Path) -> dict[str, tuple[bytes, int]]:
    directory = directory.resolve(strict=True)
    if directory.is_relative_to(source.resolve()) or directory.is_relative_to(worktrees.resolve()):
        raise ValueError("install projection definitions separately from the reviewed repository and PR worktrees")
    files = {}
    for path in sorted(directory.rglob("*")):
        if path.is_symlink():
            raise ValueError("the trusted projection bundle must contain regular files")
        if path.is_file():
            files[path.relative_to(directory).as_posix()] = (path.read_bytes(), path.stat().st_mode & 0o755)
    return files


def compare_projections(
    settings: RepoProjections, repo: str, source: Path, inventory: dict, config: NyanpasuConfig
) -> dict:
    cache = config.state_dir / "projections"
    results = {}
    paths = [file["path"] for file in inventory["files"]]
    if inventory.get("path_encoding") == "percent":
        paths = [unquote(path, errors="surrogateescape") for path in paths]
    external = None
    version = ""
    for projection in settings.enabled:
        result = {"section": projection.section, "status": "unmatched"}
        if any(fnmatchcase(path, pattern) for path in paths for pattern in projection.paths):
            try:
                if external is None:
                    external = (
                        _trusted_files(settings.definitions, source, config.worktrees_dir)
                        if settings.definitions
                        else {}
                    )
                python_graph = projection.id in PYTHON_GRAPHS and f"{projection.id}.json" not in external
                bundle = _python_bundle(settings, projection) if python_graph else external
                # Hash and execute the same bytes. Packaged graphs run in isolation from external definitions.
                version = version or _run(["projections", "--version"], cache.parent)
                digests = [
                    (name, mode, hashlib.sha256(content).hexdigest()) for name, (content, mode) in bundle.items()
                ]
                implementation = json.dumps([CACHE_VERSION, version, digests])
                definition = json.loads(bundle.get(f"{projection.id}.json", (b"{}", 0))[0])
                if not isinstance(definition, dict) or definition.get("id") != projection.id:
                    raise ValueError(f"trusted definition {projection.id}.json is missing")
                if projection.trust or python_graph:
                    extractor = definition.get("extractor")
                    if not isinstance(extractor, dict) or extractor.get("access") != "files":
                        raise ValueError("trusted execution requires a file-only custom extractor")
                result.update(
                    _compare(
                        repo, source, inventory, projection, bundle, cache, implementation, python_graph=python_graph
                    )
                )
            except (OSError, ValueError, KeyError, IndexError, subprocess.TimeoutExpired) as exc:
                result.update(status="failed", error=str(exc))
        results[projection.id] = result
    return results
