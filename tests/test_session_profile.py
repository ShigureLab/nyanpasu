from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING

import pytest
from httpx import ASGITransport, AsyncClient

from nyanpasu.config import NyanpasuConfig
from nyanpasu.models import AgentTask, SubtaskRequest, TaskAction, TaskRunResult, TaskStatus
from nyanpasu.store import StateStore
from nyanpasu.web import create_app
from tests.schema_v6 import revert_to_v6

if TYPE_CHECKING:
    from pathlib import Path


def task(config: NyanpasuConfig, task_id: str) -> AgentTask:
    return AgentTask(
        task_id=task_id,
        context_key="test:profile",
        action=TaskAction.RUN,
        prompt="Profile",
        execution=config.resolve_execution(),
        metadata={"triggers": [{"kind": "review_command", "body": "hidden"}]},
    )


@pytest.mark.anyio
async def test_profile_recovers_rounds_waits_retries_nested_streams_and_merged_inputs(tmp_path: Path):
    config = NyanpasuConfig(state_dir=tmp_path)
    store = StateStore(config.db_path)
    execution = config.resolve_execution()
    store.record_task(task(config, "first"))
    store.mark_task_running("first", None)
    store.bind_task_execution("first", "main", "t1")
    child = store.create_subtask(
        "first", SubtaskRequest(request_key="a", purpose="audit", prompt="hidden"), execution=execution
    )
    store.mark_task_running(child.task_id, None)
    store.bind_task_execution(child.task_id, "audit", "t1")
    leaf = store.create_subtask(
        child.task_id,
        SubtaskRequest(request_key="b", purpose="rule", prompt="hidden", inputs={"rule_id": "R107"}),
        execution=execution,
    )
    store.wait_for_subtasks("first", [child.task_id], "any")
    store.mark_task_waiting("first")
    store.mark_task_waiting("first")
    store.cancel_task_tree(child.task_id)
    store.resume_subtasks("first")
    store.mark_task_running("first", None)
    store.bind_task_execution("first", "main", "t2")
    store.defer_task_retry("first", "overloaded", 123)
    store.mark_task_running("first", None)
    store.bind_task_execution("first", "main", "t3")
    store.record_task(task(config, "input"))
    assert store.mark_task_steered("input", "first", 1)
    store.mark_task_done(
        TaskRunResult(
            task_id="first", status=TaskStatus.COMPLETED, thread_id="main", turn_id="t3", final_message="hidden"
        )
    )
    store.record_task(task(config, "next"))
    store.mark_task_running("next", None)
    store.bind_task_execution("next", "main", "t4")
    app = create_app(config)
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as client:
        assert (await client.get("/api/sessions/unknown/profile")).status_code == 404
        assert (await client.get("/api/sessions/agy:main/profile")).status_code == 404
        result = await client.get("/api/sessions/main/profile")
        assert result.status_code == 200
        assert "hidden" not in result.text
        first, audit, rule, last = result.json()["streams"]
        assert [first["task_id"], last["task_id"]] == ["first", "next"]
        trigger, merged = first["inputs"]
        assert trigger["route"] == "trigger" and trigger["source"] is None
        assert merged["route"] == "merged" and merged["label"] == "review_command"
        assert merged["at"] == store.task_run("input").created_at
        assert len(first["turns"]) == 3
        assert [p["state"] for p in first["phases"]] == [
            "queued",
            "setup",
            "running",
            "waiting",
            "queued",
            "setup",
            "running",
            "retry",
            "setup",
            "running",
        ]
        wait = first["phases"][3]
        assert wait["waiting_for"] == [child.task_id] and wait["wait_mode"] == "any"
        assert first["phases"][2]["start"] == first["turns"][0]
        assert sum(p["end"] - p["start"] for p in first["phases"]) == pytest.approx(first["end"] - first["start"])
        assert rule["task_id"] == leaf.task_id and rule["parent_id"] == audit["task_id"]
        assert rule["title"] == "rule · R107" and rule["session_id"] is None
        assert rule["status"] == audit["status"] == "cancelled"
        assert last["status"] == "running"
        assert last["end"] >= last["turns"][0]
        sub = (await client.get("/api/sessions/audit/profile")).json()["streams"]
        assert sub == [audit, rule]


@pytest.mark.anyio
async def test_profile_v6_history_has_turns_and_elapsed_time_without_invented_phases(tmp_path: Path):
    config = NyanpasuConfig(state_dir=tmp_path)
    store = StateStore(config.db_path)
    for key in ("old", "active"):
        store.record_task(task(config, key))
        store.mark_task_running(key, None)
        store.bind_task_execution(key, "thread", key, "agy")
    store.mark_task_failed("old", "failure ghp_" + "s" * 32 + "\nTraceback with details")
    with sqlite3.connect(config.db_path) as conn:
        revert_to_v6(conn)
        conn.executescript("""
          CREATE TABLE github_event_journal(delivery_id TEXT PRIMARY KEY,source TEXT,event_created_at TEXT,created_at REAL,result_json TEXT);
          INSERT INTO github_event_journal VALUES('old','pr_timeline_poll','2026-01-01T00:00:00Z',1767225700,NULL);
          INSERT INTO github_event_journal VALUES('steer','ci_poll','2026-01-01T00:00:14Z',1767225714,'{"steered_into":"old"}');
        """)
    upgraded = StateStore(config.db_path)
    upgraded.mark_task_interrupted("active", "restarting")
    upgraded.record_task(task(config, "steer"))
    assert upgraded.mark_task_steered("steer", "old", 1)
    app = create_app(config)
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as client:
        old, active = (await client.get("/api/sessions/agy:thread/profile")).json()["streams"]
        assert old["error"] == "failure [REDACTED]"
        trigger, steering = old["inputs"]
        assert trigger["occurred_at"] == "2026-01-01T00:00:00Z" and trigger["observed_at"] == 1767225700
        assert steering["source"] == "ci_poll" and steering["route"] == "steered"
        assert old["phases"][0]["state"] == "untracked"
        assert old["phases"][0]["end"] == old["end"]
        assert old["turns"] == [upgraded.task_turns("old")[0]["started_at"]]
        assert [p["state"] for p in active["phases"]] == ["untracked", "queued"]
