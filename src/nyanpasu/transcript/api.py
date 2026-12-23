from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response

from nyanpasu.presentation import task_execution, task_title
from nyanpasu.redaction import redact
from nyanpasu.transcript.models import (
    ContentPage,
    ModelUsageSnapshot,
    SearchResults,
    SessionDetail,
    SessionPage,
    SessionProfile,
    SessionTaskTree,
    TaskDetail,
    TaskPage,
    TranscriptChanges,
    TranscriptEntry,
    TranscriptWindow,
)
from nyanpasu.transcript.profile import session_profile
from nyanpasu.transcript.queries import TASKS, CursorError
from nyanpasu.transcript.source import SourceUnavailable
from nyanpasu.transcript.usage import ModelUsageReader

if TYPE_CHECKING:
    from collections.abc import Callable

    from nyanpasu.config import NyanpasuConfig
    from nyanpasu.transcript.queries import TranscriptReader

PageSize = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0)]
Search = Annotated[str, Query(max_length=256)]


def dashboard_router(
    config: NyanpasuConfig, reader: TranscriptReader, runtime_info: Callable[[], dict[str, Any]]
) -> APIRouter:
    router = APIRouter(prefix="/api")
    usage_reader = ModelUsageReader(config, reader)

    @router.get("/overview")
    def overview():
        with reader.connect() as conn:
            counts = dict(conn.execute("SELECT status,count(*) FROM task_runs GROUP BY status").fetchall())
            executions = [
                dict(row)
                for row in conn.execute("""
                    SELECT backend,coalesce(json_extract(task_json,'$.kind'),'default') AS kind,status,count(*) AS count
                    FROM task_runs GROUP BY backend,kind,status ORDER BY backend,kind,status
                """)
            ]
        return {
            "generated_at": time.time(),
            "service": "available",
            "task_counts": counts,
            "executions": executions,
            "session_source": "native",
        }

    @router.get("/sessions", response_model=SessionPage)
    async def sessions(
        q: Search = "",
        state: str = "",
        context: str = "",
        offset: Offset = 0,
        limit: PageSize = 50,
        include_subtasks: bool = True,
    ):
        return await reader.sessions(q, state, context, offset, limit, include_subtasks=include_subtasks)

    @router.get("/sessions/{session_id}", response_model=SessionDetail, response_model_exclude_unset=True)
    async def session(session_id: str, offset: Offset = 0, limit: PageSize = 100):
        return await reader.session(session_id, offset, limit)

    @router.get("/sessions/{session_id}/task-tree", response_model=SessionTaskTree)
    def task_tree(session_id: str, offset: Offset = 0, limit: PageSize = 10):
        return reader.task_tree(session_id, offset, limit)

    @router.get("/sessions/{session_id}/profile", response_model=SessionProfile)
    def profile(session_id: str):
        with reader.connect() as conn:
            snapshot, bindings = session_profile(conn, session_id)
        usage_reader.add_profile_usage(snapshot, bindings)
        return snapshot

    @router.get("/sessions/{session_id}/prompts", response_model=list[TranscriptEntry])
    async def prompts(session_id: str):
        return await reader.prompts(session_id)

    @router.get("/sessions/{session_id}/transcript", response_model=TranscriptWindow | TranscriptChanges)
    async def transcript(
        session_id: str,
        before: str | None = None,
        after_window: str | None = None,
        around: str | None = None,
        after: str | None = None,
        limit: PageSize = 50,
    ):
        try:
            return await reader.window(
                session_id, before=before, after_window=after_window, around=around, after=after, limit=limit
            )
        except CursorError as exc:
            raise HTTPException(exc.status, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.get("/sessions/{session_id}/entries/{entry_id}", response_model=TranscriptEntry)
    async def entry(session_id: str, entry_id: str):
        return await reader.entry(session_id, entry_id)

    @router.get("/sessions/{session_id}/search", response_model=SearchResults)
    async def search(
        session_id: str,
        q: Search = "",
        task: str | None = None,
        kind: str | None = None,
        errors: bool = False,
        offset: Offset = 0,
        limit: PageSize = 50,
    ):
        if not q and not errors:
            raise HTTPException(400, "Provide search text or select errors")
        return await reader.search(session_id, q, task_id=task, kind=kind, errors=errors, offset=offset, limit=limit)

    @router.get("/sessions/{session_id}/content/{ref}", response_model=ContentPage)
    async def content(
        session_id: str,
        ref: str,
        offset: Offset = 0,
        limit: Annotated[int, Query(ge=4, le=65536)] = 65536,
        download: bool = False,
        tail: bool = False,
    ):
        try:
            if download:
                return Response(
                    await reader.download(session_id, ref),
                    media_type="text/plain",
                    headers={"Content-Disposition": f'attachment; filename="{ref}.txt"'},
                )
            return await reader.content(session_id, ref, offset, limit, tail=tail)
        except CursorError:
            raise
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.get("/sessions/{session_id}/export")
    async def export(session_id: str, format: Literal["markdown", "jsonl"] = "markdown", task: str | None = None):
        return Response(
            await reader.export(session_id, format, task),
            media_type="text/plain",
            headers={
                "Content-Disposition": f'attachment; filename="{session_id}.{"md" if format == "markdown" else "jsonl"}"'
            },
        )

    @router.get("/tasks", response_model=TaskPage)
    def tasks(
        q: Search = "",
        state: str = "",
        plugin: str = "",
        backend: str = "",
        kind: str = "",
        offset: Offset = 0,
        limit: PageSize = 50,
    ):
        where, args = ["1=1"], []
        if q:
            where.append("(instr(lower(r.context_key),lower(?))>0 OR instr(lower(r.task_json),lower(?))>0)")
            args.extend([q, q])
        if state:
            where.append("r.status=?")
            args.append(state)
        if plugin:
            where.append(
                "coalesce(json_extract(r.task_json,'$.metadata.plugin_id'),json_extract(r.task_json,'$.metadata.source_plugin_id'),'core')=?"
            )
            args.append(plugin)
        if backend:
            where.append("r.backend=?")
            args.append(backend)
        if kind:
            where.append("coalesce(json_extract(r.task_json,'$.kind'),'default')=?")
            args.append(kind)
        with reader.connect() as conn:
            total = conn.execute(f"SELECT count(*) FROM ({TASKS}) r WHERE {' AND '.join(where)}", args).fetchone()[0]
            rows = conn.execute(
                f"""
                SELECT r.task_id,r.context_key,r.action,r.status,r.updated_at,r.created_at,
                       substr(r.error,1,1000) AS error,r.session_id,r.session_backend AS backend,
                       coalesce(json_extract(r.task_json,'$.metadata.plugin_id'),json_extract(r.task_json,'$.metadata.source_plugin_id'),'core') AS plugin_id,
                       r.task_json,
                       r.coalesced_into,r.spawned_by_task_id,r.context_generation
                FROM ({TASKS}) r
                WHERE {" AND ".join(where)}
                ORDER BY (r.status='running') DESC,(r.status='waiting') DESC,(r.status='queued') DESC,r.updated_at DESC
                LIMIT ? OFFSET ?
            """,
                (*args, limit, offset),
            ).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            task = json.loads(item.pop("task_json"))
            item["title"] = task_title(task)
            item.update(task_execution(task))
            items.append(item)
        return {"items": redact(items), "total": total, "has_more": offset + len(rows) < total}

    @router.get("/tasks/{task_id}", response_model=TaskDetail, response_model_exclude_unset=True)
    async def task(task_id: str):
        with reader.connect() as conn:
            row = conn.execute(f"SELECT * FROM ({TASKS}) WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                raise HTTPException(404, "Task not found")
            data = dict(row)
            data["task"] = json.loads(data.pop("task_json"))
            data.update(task_execution(data["task"]))
            evidence = conn.execute(
                "SELECT wait_for,subtask_result FROM task_runs WHERE task_id=?", (task_id,)
            ).fetchone()
            data["waiting_for"] = json.loads(evidence["wait_for"] or "[]")
            data["subtask_result"] = json.loads(evidence["subtask_result"]) if evidence["subtask_result"] else None
            data["children"] = [
                {
                    "task_id": child["task_id"],
                    "status": child["status"],
                    "context_key": child["context_key"],
                    "backend": child["backend"],
                    **task_execution(json.loads(child["task_json"])),
                }
                for child in conn.execute(
                    "SELECT task_id,status,context_key,backend,task_json FROM task_runs WHERE spawned_by_task_id=? ORDER BY created_at",
                    (task_id,),
                )
            ]
            scope = conn.execute(
                "SELECT lifecycle FROM context_scopes WHERE context_key=? AND generation=?",
                (data["context_key"], data["context_generation"]),
            ).fetchone()
            data["lifecycle"] = scope["lifecycle"] if scope else "closed"
            if data["coalesced_into"]:
                target = conn.execute(
                    "SELECT turn_id FROM task_runs WHERE task_id=?", (data["coalesced_into"],)
                ).fetchone()
                data["turn_id"] = target["turn_id"] if target else None
        data["entry_id"] = None
        if data["session_id"] and data["turn_id"]:
            try:
                snapshot = await reader.snapshot(data["session_id"])
                data["entry_id"] = next(
                    (entry.entry_id for entry in snapshot.entries if entry.turn_id == data["turn_id"]), None
                )
            except SourceUnavailable as exc:
                data["history_error"] = str(exc)
        return redact(data)

    @router.get("/tasks/{task_id}/artifacts/{artifact_index}")
    def artifact(task_id: str, artifact_index: int):
        with reader.connect() as conn:
            row = conn.execute("SELECT subtask_result FROM task_runs WHERE task_id=?", (task_id,)).fetchone()
        result = json.loads(row["subtask_result"]) if row and row["subtask_result"] else {}
        artifacts = result.get("artifacts", [])
        if artifact_index < 0 or artifact_index >= len(artifacts):
            raise HTTPException(404, "Artifact not found")
        item = artifacts[artifact_index]
        path = Path(item["path"]).resolve()
        if not path.is_relative_to((config.state_dir / "artifacts" / "subtasks").resolve()):
            raise HTTPException(404, "Artifact not found")
        try:
            content = path.read_bytes()
        except FileNotFoundError as exc:
            raise HTTPException(404, "Artifact is unavailable") from exc
        if hashlib.sha256(content).hexdigest() != item["sha256"]:
            raise HTTPException(409, "Artifact no longer matches its recorded digest")
        return Response(
            content,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": f'attachment; filename="artifact-{artifact_index}"',
            },
        )

    @router.get("/plugins")
    def plugins():
        with reader.connect() as conn:
            rows = conn.execute("""
                SELECT coalesce(json_extract(task_json,'$.metadata.plugin_id'),json_extract(task_json,'$.metadata.source_plugin_id'),'core') AS plugin_id,
                       status,action,count(*) AS count,max(updated_at) AS last_updated_at
                FROM task_runs GROUP BY plugin_id,status,action
            """).fetchall()
        enabled = set(config.enabled_plugin_ids)
        ids = sorted(enabled | {row["plugin_id"] for row in rows})
        return {
            "items": [
                {
                    "plugin_id": name,
                    "enabled": name in enabled,
                    "tasks": [dict(row) for row in rows if row["plugin_id"] == name],
                    "event_coverage": "Submitted task records; plugin event journal is not exposed",
                }
                for name in ids
            ]
        }

    @router.get("/runtime")
    def runtime():
        with reader.connect() as conn:
            leases = [dict(row) for row in conn.execute("SELECT * FROM context_leases ORDER BY expires_at DESC")]
        observed = runtime_info()
        return {
            "default_execution": config.resolve_execution().model_dump(mode="json"),
            "task_kinds": {kind: config.resolve_execution(kind).model_dump(mode="json") for kind in config.tasks.kinds},
            "backends": {
                name: {
                    "driver": backend.driver,
                    "command": list(backend.process.command),
                    "connection": "idle",
                    "diagnostics": [],
                    **redact(observed.get("backends", {}).get(name, {})),
                }
                for name, backend in config.backends.items()
            },
            "concurrency": config.runtime.concurrency,
            "turn_concurrency": config.runtime.turn_concurrency,
            "concurrency_scope": "root executions; descendants share the root slot, including while waiting",
            "leases": leases,
            "generated_at": time.time(),
        }

    @router.get("/model-usage", response_model=ModelUsageSnapshot)
    async def model_usage(prefer_cached: bool = False):
        return await usage_reader.read(prefer_cached=prefer_cached)

    return router
