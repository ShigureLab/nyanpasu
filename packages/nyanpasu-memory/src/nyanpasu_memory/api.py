from __future__ import annotations

import json
from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, HTTPException, Query

from nyanpasu.models import AgentTask
from nyanpasu.transcript.models import MemoryInjectionPage, MemoryPage, ReviewerPage, ReviewerUses
from nyanpasu.transcript.source import iso_time
from nyanpasu_memory.context import audiences
from nyanpasu_memory.store import MemoryAccess, MemoryNotFound, MemoryService, MemorySource

if TYPE_CHECKING:
    from nyanpasu.config import NyanpasuConfig
    from nyanpasu.transcript.queries import TranscriptReader


def memory_router(config: NyanpasuConfig, reader: TranscriptReader, memory: MemoryService) -> APIRouter:
    """Operators inspect the entire corpus or an existing task's memory scope."""
    router = APIRouter(prefix="/api/memory")

    def access_for_task(task_id: str | None) -> tuple[MemoryAccess, set[str] | None]:
        if task_id is None:
            return MemoryAccess(memory.list_domains()), None
        with reader.connect() as conn:
            row = conn.execute("SELECT task_json FROM task_runs WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "Task not found")
        task = AgentTask.model_validate_json(row["task_json"])
        allowed = audiences(task, config.memory.profile(task.kind))
        return (task.memory if allowed else MemoryAccess()), allowed

    @router.get("", response_model=MemoryPage)
    def search_memory(
        task_id: str | None = None,
        domain: Annotated[str | None, Query(max_length=4096)] = None,
        q: Annotated[str, Query(max_length=256)] = "",
        topic: Annotated[str, Query(max_length=256)] = "",
        knowledge_q: Annotated[str, Query(max_length=256)] = "",
        audience: Annotated[str, Query(max_length=160)] = "",
        offset: Annotated[int, Query(ge=0)] = 0,
        knowledge_offset: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=50)] = 50,
    ):
        access, allowed = access_for_task(task_id)
        if not config.memory.enabled:
            return {
                "enabled": False,
                "count": 0,
                "domains": [],
                "topics": [],
                "items": [],
                "knowledge": [],
                "knowledge_count": 0,
                "knowledge_matches": 0,
                "audiences": [],
                "language": config.memory.language,
                "has_more": False,
            }
        if domain is not None and domain not in access.read_domains:
            raise HTTPException(404, "Memory domain not found")
        description = memory.describe(access)
        domains = description["domains"]
        if domain is not None:
            access = MemoryAccess((domain,))
            description = memory.describe(access)
        sources = memory.search(access, q, topics=(topic,) if topic else (), limit=limit + 1, offset=offset)
        entries = [
            item
            for batch in memory.knowledge_batches(access)
            for item in batch.entries()
            if allowed is None or item.audience in allowed
        ]
        term = knowledge_q.strip().casefold()
        matches = [
            item
            for item in entries
            if (not audience or item.audience == audience)
            and (
                not term
                or term
                in " ".join(
                    [
                        item.id,
                        item.context_key,
                        item.subject,
                        item.body,
                        *item.topics,
                        *item.symbols,
                        *item.paths,
                        *item.sources,
                    ]
                ).casefold()
            )
        ]
        matches.sort(key=lambda item: (item.updated_at, item.id), reverse=True)
        return {
            "enabled": True,
            **description,
            "domains": domains,
            "items": [
                {key: value for key, value in source.to_dict().items() if key != "body"} for source in sources[:limit]
            ],
            "knowledge": matches[knowledge_offset : knowledge_offset + limit],
            "knowledge_count": len(entries),
            "knowledge_matches": len(matches),
            "audiences": sorted({item.audience for item in entries}),
            "language": config.memory.language,
            "has_more": len(sources) > limit,
        }

    @router.get("/injections", response_model=MemoryInjectionPage)
    def memory_injections(
        task_id: str, limit: Annotated[int, Query(ge=1, le=100)] = 20, offset: Annotated[int, Query(ge=0)] = 0
    ):
        access_for_task(task_id)
        if not config.memory.enabled:
            return {"items": [], "has_more": False}
        with reader.connect() as conn:
            rows = conn.execute(
                """SELECT backend,thread_id,turn_id,started_at,memory_context_json
                   FROM task_turns WHERE task_id=? AND memory_context_json IS NOT NULL
                   ORDER BY started_at DESC,backend,thread_id,turn_id LIMIT ? OFFSET ?""",
                (task_id, limit + 1, offset),
            ).fetchall()
        return {
            "items": [
                {
                    **json.loads(row["memory_context_json"]),
                    "backend": row["backend"],
                    "thread_id": row["thread_id"],
                    "turn_id": row["turn_id"],
                    "started_at": iso_time(row["started_at"]),
                }
                for row in rows[:limit]
            ],
            "has_more": len(rows) > limit,
        }

    @router.get("/reviewers", response_model=ReviewerPage)
    def reviewers():
        if not config.memory.enabled:
            return {"items": []}
        profiles = memory.reviewer_profiles(MemoryAccess(memory.list_domains()))
        return {"items": sorted(profiles, key=lambda p: (-len(p.preferences), -p.reviewed_prs, p.actor.casefold()))}

    @router.get("/reviewers/{preference_id}/uses", response_model=ReviewerUses)
    def uses(preference_id: str):
        if not config.memory.enabled:
            return {"items": []}
        with reader.connect() as conn:
            rows = conn.execute(
                """
                SELECT t.task_id, t.turn_id, t.started_at,
                       json_extract(s.value,'$.revision') AS revision,
                       json_extract(s.value,'$.reason') AS reason
                FROM task_turns t, json_each(t.memory_context_json,'$.selected') s
                WHERE instr(t.memory_context_json,?)>0 AND json_extract(s.value,'$.id')=?
                ORDER BY t.started_at DESC LIMIT 20
            """,
                (preference_id, preference_id),
            ).fetchall()
        return {"items": [{**dict(r), "started_at": iso_time(r["started_at"])} for r in rows]}

    @router.get("/{source_id}", response_model=MemorySource)
    def read_memory(source_id: str, task_id: str | None = None):
        access, _ = access_for_task(task_id)
        if not config.memory.enabled:
            raise HTTPException(404, "Memory is disabled")
        try:
            return memory.read(access, source_id).to_dict()
        except MemoryNotFound as exc:
            raise HTTPException(404, "Memory not found") from exc

    return router
