from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from nyanpasu_memory.context import MEMORY_CONTEXT_MAX_BYTES

from nyanpasu.models import TaskStatus
from tests.test_agent import FakeCodex
from tests.test_hybrid_memory import PUBLIC, config_for, make_agent, task
from tests.test_memory import point


@pytest.mark.anyio
async def test_resumed_context_never_queries_or_replays_memory(tmp_path, monkeypatch):
    worker = FakeCodex(new_session_id="worker-session")
    agent = make_agent(config_for(tmp_path), codex=worker)
    agent.memory.checkpoint_source(
        PUBLIC,
        "prior-task",
        context_key="shared",
        context_generation=1,
        source_order=0,
        input_digest="source-input",
        cursor=1,
        complete=True,
        title="Verified routing",
        body="Verified routing evidence.",
        topics=["routing"],
        sources=["tool:verification"],
    )
    recall = AsyncMock(wraps=agent.memory_plugin.context)
    monkeypatch.setattr(agent.memory_plugin, "context", recall)
    try:
        for index, text in enumerate(("Original routing decision", "Revised routing decision")):
            snapshot = agent.memory.snapshot_context(PUBLIC, "shared", 1)
            batch = agent.memory.publish_knowledge(PUBLIC, snapshot, [point(text)])
            summary = next(batch.entries())
            request = task(f"turn-{index}").model_copy(update={"context_key": "shared"})
            result = await agent.run_now(request)
            assert result.status is TaskStatus.COMPLETED
            records = agent.store.task_turns(request.task_id)
            assert len(records) == 1
            if index == 0:
                audit = json.loads(records[0]["memory_context_json"])
                assert audit["prompt"] in worker.instructions[index]
                assert audit["bytes"] == len(audit["prompt"].encode("utf-8")) <= MEMORY_CONTEXT_MAX_BYTES
                assert audit["selected"] == [
                    {"id": summary.id, "revision": summary.revision, "reason": "current_context"}
                ]
                assert summary.body in worker.instructions[index]
            else:
                assert records[0]["memory_context_json"] is None
                assert records[0]["developer_instructions"] is None
                assert worker.instructions[index] == ""
                assert summary.body not in worker.prompts[index]
        recall.assert_awaited_once()
        assert worker.calls[0][1] is None and worker.calls[1][1] == "worker-session"
    finally:
        await agent.shutdown()
