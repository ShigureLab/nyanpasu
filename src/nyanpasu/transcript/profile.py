from __future__ import annotations

import json
import time
from collections import defaultdict
from typing import TYPE_CHECKING, Any

from nyanpasu.presentation import task_title
from nyanpasu.redaction import redact
from nyanpasu.transcript.history import session_key
from nyanpasu.transcript.models import ProfileInput, ProfileStream, SessionProfile, TaskPhase
from nyanpasu.transcript.source import RecordNotFound

if TYPE_CHECKING:
    import sqlite3

TERMINAL = {"completed", "failed", "cancelled"}


def _trigger(task: dict[str, Any]) -> dict[str, Any]:
    triggers = task.get("metadata", {}).get("triggers")
    if isinstance(triggers, list) and triggers and isinstance(triggers[0], dict):
        return triggers[0]
    return {}


def _label(task: dict[str, Any]) -> str:
    kind = _trigger(task).get("kind")
    if isinstance(kind, str) and kind:
        return redact(kind[:80])
    title = task_title(task)
    metadata = task.get("metadata", {})
    inputs = metadata.get("inputs")
    if isinstance(inputs, dict) and isinstance(inputs.get("rule_id"), str):
        title = redact(f"{title} · {inputs['rule_id'][:40]}")
    return f"{title} · follow-up" if metadata.get("followup_of") else title


def _journal(conn: sqlite3.Connection, ids: list[str]) -> dict[str, sqlite3.Row]:
    # The optional reviewer journal also covers events admitted before profiling.
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='github_event_journal'").fetchone():
        return {}
    rows = conn.execute(
        """SELECT delivery_id,source,event_created_at,created_at,
        json_extract(result_json,'$.steered_into') AS target
        FROM github_event_journal WHERE delivery_id IN (SELECT value FROM json_each(?))""",
        (json.dumps(ids),),
    )
    return {row["delivery_id"]: row for row in rows}


def _input(row: sqlite3.Row, task: dict[str, Any], event: sqlite3.Row | None) -> ProfileInput:
    trigger = _trigger(task)
    target = row["coalesced_into"]
    return ProfileInput(
        at=row["created_at"],
        label=_label(task),
        route="steered" if target and event and event["target"] == target else "merged" if target else "trigger",
        actor=redact(trigger.get("actor")) or None,
        reviewer=redact(trigger.get("reviewer")) or None,
        source=event["source"] if event else None,
        occurred_at=event["event_created_at"] if event else None,
        observed_at=event["created_at"] if event else None,
    )


def _error(message: str | None) -> str | None:
    if not message or not message.strip():
        return None
    lines = message.rstrip().splitlines()
    return redact(lines[0].strip() or lines[-1])[:360]


def _phases(start: float, end: float, changes: list[sqlite3.Row], turns: list[float]) -> list[TaskPhase]:
    phases = []
    first = changes[0]["at"] if changes else end
    if start < first:
        phases.append(TaskPhase(start=start, end=first, state="untracked"))
    for index, change in enumerate(changes):
        state = change["phase"]
        if state in TERMINAL:
            break
        left = change["at"]
        right = changes[index + 1]["at"] if index + 1 < len(changes) else end
        if state == "running":
            receipt = next((t for t in turns if left <= t <= right), right)
            if receipt > left:
                phases.append(TaskPhase(start=left, end=receipt, state="setup"))
            left = receipt
        if left < right:
            phases.append(
                TaskPhase(
                    start=left,
                    end=right,
                    state=state,
                    waiting_for=json.loads(change["wait_for"] or "[]"),
                    wait_mode=change["wait_mode"],
                )
            )
    return phases


def session_profile(conn: sqlite3.Connection, session_id: str) -> tuple[SessionProfile, list[sqlite3.Row]]:
    """Read one scheduler snapshot, without loading native logs or child results."""
    backend, sep, thread = session_id.partition(":")
    if not sep:
        backend, thread = "codex", session_id
    conn.execute("BEGIN")
    rows = conn.execute(
        """
        WITH RECURSIVE tree(task_id) AS (
            SELECT task_id FROM task_runs WHERE backend=? AND thread_id=? AND coalesced_into IS NULL
            UNION SELECT r.task_id FROM task_runs r JOIN tree ON r.spawned_by_task_id=tree.task_id
        )
        SELECT r.task_id,r.spawned_by_task_id,r.thread_id,r.backend,r.created_at,r.updated_at,
               r.status,r.task_json,r.error,r.coalesced_into FROM tree JOIN task_runs r USING(task_id)
        WHERE r.coalesced_into IS NULL ORDER BY r.created_at,r.task_id
    """,
        (backend, thread),
    ).fetchall()
    if not rows or session_key(backend, thread) != session_id:
        raise RecordNotFound("Session is not associated with a Nyanpasu task")
    now = time.time()
    ids = json.dumps([row["task_id"] for row in rows])
    changes: dict[str, list[sqlite3.Row]] = defaultdict(list)
    turns: dict[str, list[float]] = defaultdict(list)
    merged: dict[str, list[ProfileInput]] = defaultdict(list)
    for row in conn.execute(
        "SELECT * FROM task_transitions WHERE task_id IN (SELECT value FROM json_each(?)) ORDER BY rowid", (ids,)
    ):
        changes[row["task_id"]].append(row)
    bindings = conn.execute(
        """SELECT task_id,backend,thread_id,turn_id,started_at FROM task_turns
           WHERE task_id IN (SELECT value FROM json_each(?)) ORDER BY started_at,rowid""",
        (ids,),
    ).fetchall()
    for row in bindings:
        turns[row["task_id"]].append(row["started_at"])
    inputs = conn.execute(
        """SELECT task_id,coalesced_into,created_at,task_json FROM task_runs
           WHERE coalesced_into IN (SELECT value FROM json_each(?)) ORDER BY created_at""",
        (ids,),
    ).fetchall()
    events = _journal(
        conn, [r["task_id"] for r in rows if not r["spawned_by_task_id"]] + [r["task_id"] for r in inputs]
    )
    for row in inputs:
        merged[row["coalesced_into"]].append(_input(row, json.loads(row["task_json"]), events.get(row["task_id"])))
    streams = []
    for row in rows:
        task_id = row["task_id"]
        task = json.loads(row["task_json"])
        if task_id in events or _trigger(task):
            merged[task_id].insert(0, _input(row, task, events.get(task_id)))
        start = row["created_at"]
        history = changes[task_id]
        end = now
        if row["status"] in TERMINAL:
            end = history[-1]["at"] if history else row["updated_at"]
        streams.append(
            ProfileStream(
                task_id=task_id,
                parent_id=row["spawned_by_task_id"],
                title=_label(task),
                session_id=session_key(row["backend"], row["thread_id"]) if row["thread_id"] else None,
                status=row["status"],
                backend=row["backend"],
                model=redact((task.get("execution") or {}).get("model")),
                revision=redact((task.get("workspace") or {}).get("revision")),
                start=start,
                end=end,
                phases=_phases(start, end, history, turns[task_id]),
                turns=turns[task_id],
                inputs=merged[task_id],
                error=_error(row["error"]) if row["status"] in {"failed", "cancelled"} else None,
            )
        )
    return SessionProfile(streams=streams), bindings
