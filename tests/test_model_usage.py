from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from nyanpasu.config import NyanpasuConfig, ServerConfig
from nyanpasu.models import AgentTask, SubtaskRequest, TaskAction
from nyanpasu.store import StateStore
from nyanpasu.targets import ExecutionOverride
from nyanpasu.transcript import usage_logs
from nyanpasu.transcript.codex import zstd
from nyanpasu.transcript.models import ModelUsageTotals
from nyanpasu.transcript.pricing import estimate_api_cost
from nyanpasu.transcript.queries import TranscriptReader
from nyanpasu.transcript.usage import ModelUsageReader, agy_calls
from nyanpasu.web import create_app
from tests.claude_source import SESSION, write_session

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.anyio
async def test_usage_preview_reuses_last_successful_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    config = NyanpasuConfig(state_dir=tmp_path)
    StateStore(config.db_path)
    reader = ModelUsageReader(
        config, TranscriptReader(config.db_path, lambda _: pytest.fail("unexpected history read"))
    )
    clock = 0
    monkeypatch.setattr("nyanpasu.transcript.usage.monotonic", lambda: clock)

    first, concurrent = await asyncio.gather(reader.read(prefer_cached=True), reader.read())
    assert concurrent is first
    assert not first.stale
    clock = 29
    assert await reader.read(prefer_cached=True) == first
    clock = 30
    preview = await reader.read(prefer_cached=True)
    assert preview.stale and preview.periods == first.periods
    assert not first.stale

    with monkeypatch.context() as patch:

        def fail():
            raise OSError("scan failed")

        patch.setattr(reader, "_read", fail)
        with pytest.raises(OSError, match="scan failed"):
            await reader.read()
        assert await reader.read(prefer_cached=True) == preview

    refreshed, concurrent = await asyncio.gather(reader.read(), reader.read())
    assert refreshed is concurrent and refreshed is not first
    assert not refreshed.stale
    assert await reader.read(prefer_cached=True) == refreshed


@pytest.mark.anyio
async def test_model_usage_reads_native_history_and_refreshes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    codex, claude = tmp_path / "codex", tmp_path / "claude"
    config = NyanpasuConfig(
        state_dir=tmp_path / "state",
        server=ServerConfig(token=SecretStr("fixture-token")),
        backends={
            "codex": {"driver": "codex", "process": {"env": {"CODEX_HOME": str(codex)}}},
            "claude": {"driver": "claude-code", "process": {"env": {"CLAUDE_CONFIG_DIR": str(claude)}}},
        },
    )
    store = StateStore(config.db_path)
    thread = "cbdbbc63-61bc-4d3c-931b-1cabec7f9891"
    task = AgentTask(
        task_id="root",
        context_key="project:review",
        action=TaskAction.RUN,
        prompt="Check",
        kind="review",
        execution=config.resolve_execution(),
    )
    store.record_task(task)
    store.mark_task_running(task.task_id, None)
    store.bind_task_execution(task.task_id, thread, "modern")
    subtask = store.create_subtask(
        task.task_id,
        SubtaskRequest(request_key="child", prompt="Check a module", purpose="module-review", kind="review.audit"),
        execution=config.resolve_execution(override=ExecutionOverride(backend="claude")),
    )
    store.bind_task_execution(subtask.task_id, SESSION, "claude-turn", "claude")
    missing = AgentTask(
        task_id="missing",
        context_key="missing",
        action=TaskAction.RUN,
        prompt="Check",
        execution=config.resolve_execution(),
    )
    store.record_task(missing)
    store.bind_task_execution(missing.task_id, "32ebdbc4-816b-4dba-a532-bb1bde0c9747", "missing-turn")

    now = datetime(2026, 11, 24, 5, 17, tzinfo=UTC)
    monkeypatch.setattr("nyanpasu.transcript.usage.time", now.timestamp)

    def stamp(days: float) -> str:
        return (now - timedelta(days=days)).isoformat()

    def codex_record(kind: str, **payload) -> dict:
        return {"type": kind, "timestamp": stamp(0.2), "payload": payload}

    def token_count(days: float, input_tokens: int, cached: int, output: int) -> dict:
        return {
            **codex_record(
                "event_msg",
                type="token_count",
                info={
                    "total_token_usage": {
                        "input_tokens": input_tokens,
                        "cached_input_tokens": cached,
                        "output_tokens": output,
                    }
                },
            ),
            "timestamp": stamp(days),
        }

    def response(response_id: str, input_tokens: int, cached: int, output: int) -> dict:
        return codex_record(
            "token_usage_record",
            thread_id=thread,
            turn_id="modern",
            response_id=response_id,
            usage={"input_tokens": input_tokens, "cached_input_tokens": cached, "output_tokens": output},
        )

    def encode(*records: dict) -> bytes:
        return "".join(json.dumps(record) + "\n" for record in records).encode()

    data = encode(
        codex_record("session_meta", id=thread, model_provider="openai"),
        codex_record("turn_context", turn_id="older", model="codex-archive"),
        token_count(31, 3, 1, 1),
        codex_record("turn_context", turn_id="legacy", model="codex-old"),
        token_count(30, 13, 6, 3),
        token_count(7, 33, 11, 6),
        token_count(7, 33, 11, 6),
        codex_record("event_msg", type="task_started", turn_id="modern"),
        {**response("compaction", 4, 0, 1), "timestamp": stamp(1)},
        codex_record("turn_context", turn_id="modern", model="gpt-6.2-sol"),
        token_count(0.2, 33, 11, 6),
        {**response("normal", 100, 60, 9), "timestamp": stamp(0)},
        response("normal", 100, 60, 9),
        token_count(0.2, 133, 71, 15),
    )
    archive = codex / "archived_sessions" / f"rollout-2026-01-01T00-00-00-{thread}.jsonl.zst"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(zstd.compress(data))
    unrelated = archive.with_name("rollout-2026-01-01T00-00-00-82bca46e-d8bb-4d05-a284-fd123dbcd0c8.jsonl")
    unrelated.write_bytes(data)

    def claude_message(output: int) -> dict:
        return {
            "type": "assistant",
            "sessionId": SESSION,
            "timestamp": stamp(0.1),
            "message": {
                "id": "response",
                "model": "claude-model",
                "usage": {
                    "input_tokens": 40,
                    "cache_read_input_tokens": 50,
                    "cache_creation_input_tokens": 10,
                    "output_tokens": output,
                },
            },
        }

    older_message = {
        **claude_message(5),
        "timestamp": stamp(15),
        "message": {"id": "older", "model": "claude-older", "usage": {"input_tokens": 180, "output_tokens": 5}},
    }
    transcript = write_session(claude, [older_message, claude_message(4), claude_message(5)])
    transport = ASGITransport(app=create_app(config))
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/api/model-usage")).status_code == 401
        client.headers["Authorization"] = "Bearer fixture-token"
        response_data = (await client.get("/api/model-usage")).json()
        assert response_data["unavailable_sessions"] == 1
        periods = response_data["periods"]
        day = periods["last_24h"]
        week = periods["last_7d"]
        month = periods["last_30d"]
        assert {
            key: day[key]
            for key in (
                "calls",
                "cached_calls",
                "input_tokens",
                "cached_input_tokens",
                "cache_write_tokens",
                "output_tokens",
            )
        } == {
            "calls": 3,
            "cached_calls": 2,
            "input_tokens": 204,
            "cached_input_tokens": 110,
            "cache_write_tokens": 10,
            "output_tokens": 15,
        }
        assert day["cost_usd"] == pytest.approx(0.000194)
        assert day["priced_calls"] == 2
        for window, count, seconds in ((day, 24, 3600), (week, 7, 86400), (month, 30, 86400)):
            buckets = window["cost_buckets"]
            assert len(buckets) == count
            assert [b["start_at"] for b in buckets] == [now.timestamp() - i * seconds for i in range(count, 0, -1)]
            assert all(b["end_at"] == b["start_at"] + seconds for b in buckets)
            assert sum(b["calls"] for b in buckets) == window["calls"]
            assert sum(b["priced_calls"] for b in buckets) == window["priced_calls"]
            assert sum(b["cost_usd"] or 0 for b in buckets) == pytest.approx(window["cost_usd"])
        assert day["cost_buckets"][0]["cost_usd"] == pytest.approx(0.000018)
        assert day["cost_buckets"][-1]["cost_usd"] == pytest.approx(0.000176)
        assert day["cost_buckets"][1]["calls"] == 0
        assert day["cost_buckets"][-3]["calls"] == 1
        assert day["cost_buckets"][-3]["cost_usd"] is None
        assert week["cost_buckets"][-1]["priced_calls"] == 2
        assert week["cost_buckets"][-1]["calls"] == 3
        assert week["input_tokens"] == 224
        assert month["input_tokens"] == 414
        assert periods["all_time"]["input_tokens"] == 417
        assert month["cost_usd"] == pytest.approx(day["cost_usd"])
        assert periods["all_time"]["priced_calls"] == 2
        assert {agent["agent"]: agent["input_tokens"] for agent in day["by_agent"]} == {
            "review": 104,
            "review.audit": 100,
        }
        assert [agent["agent"] for agent in month["by_agent"]] == ["review.audit", "review"]
        assert sum(agent["input_tokens"] for agent in month["by_agent"]) == month["input_tokens"]
        assert {model["model"]: model["input_tokens"] for model in day["by_model"]} == {
            "gpt-6.2-sol": 104,
            "claude-model": 100,
        }
        assert {model["model"]: model["input_tokens"] for model in week["by_model"]} == {
            "gpt-6.2-sol": 104,
            "codex-old": 20,
            "claude-model": 100,
        }
        assert {model["model"]: model["input_tokens"] for model in month["by_model"]} == {
            "gpt-6.2-sol": 104,
            "codex-old": 30,
            "claude-model": 100,
            "claude-older": 180,
        }
        assert [item["session_id"] for item in day["top_sessions"]] == [thread, f"claude:{SESSION}"]
        assert [item["session_id"] for item in month["top_sessions"]] == [f"claude:{SESSION}", thread]
        assert day["top_sessions"][0]["cost_usd"] == pytest.approx(day["cost_usd"])
        assert day["top_sessions"][1]["cost_usd"] is None
        assert response_data["top_sessions"] == day["top_sessions"]
        assert response_data["by_model"] == week["by_model"]

        appended = encode(claude_message(8))
        with transcript.open("ab") as stream:
            stream.write(appended[:-1])
        assert (await client.get("/api/model-usage")).json() == response_data
        with transcript.open("ab") as stream:
            stream.write(appended[-1:])
        assert (await client.get("/api/model-usage?prefer_cached=true")).json() == response_data
        refreshed = (await client.get("/api/model-usage")).json()
        assert (await client.get("/api/model-usage?prefer_cached=true")).json() == refreshed
        assert refreshed["periods"]["last_24h"]["calls"] == 3
        assert refreshed["periods"]["last_24h"]["output_tokens"] == 18
        monkeypatch.setattr("nyanpasu.transcript.usage.time", (now + timedelta(hours=1)).timestamp)
        shifted = (await client.get("/api/model-usage")).json()["periods"]["last_24h"]
        assert shifted["calls"] == 2
        assert shifted["cost_usd"] == pytest.approx(0.000176)
        assert shifted["cost_buckets"][-1]["cost_usd"] == pytest.approx(shifted["cost_usd"])


@pytest.fixture
def usage_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "codex"
    config = NyanpasuConfig(
        state_dir=tmp_path / "state",
        backends={"codex": {"driver": "codex", "process": {"env": {"CODEX_HOME": str(home)}}}},
    )
    store = StateStore(config.db_path)
    task = AgentTask(
        task_id="task",
        context_key="context",
        action=TaskAction.RUN,
        prompt="private input",
        kind="review",
        execution=config.resolve_execution(),
    )
    store.record_task(task)
    store.bind_task_execution(task.task_id, SESSION, "turn")
    reader = TranscriptReader(config.db_path, lambda _: pytest.fail("unexpected history read"))
    log = home / "sessions" / f"rollout-{SESSION}.jsonl"
    log.parent.mkdir(parents=True)
    now = datetime(2026, 11, 24, 5, 17, tzinfo=UTC)
    monkeypatch.setattr("nyanpasu.transcript.usage.time", now.timestamp)

    def append(kind: str, *, age: int = 0, **fields):
        stamp = (now - timedelta(seconds=age)).isoformat()
        record = {"type": kind, "timestamp": stamp, "payload": fields}
        with log.open("a") as stream:
            stream.write(json.dumps(record) + "\n")

    append("session_meta", id=SESSION, model_provider="openai", instructions="private instructions")
    append("turn_context", turn_id="turn", model="gpt-6.2-sol")
    append("response_item", content="private response")
    return config, reader, log, append, now


@pytest.mark.anyio
async def test_usage_restores_snapshot_then_only_parses_new_lines(usage_history, monkeypatch):
    config, reader, _, append, _ = usage_history
    append("event_msg", type="token_count", info={"total_token_usage": {"input_tokens": 17}})
    first = await ModelUsageReader(config, reader).read()
    assert first.periods.all_time.input_tokens == 17
    cache = config.state_dir / "model-usage.sqlite3"
    assert cache.stat().st_mode & 0o077 == 0
    persisted = cache.read_bytes()
    for text in (b"private input", b"private instructions", b"private response"):
        assert text not in persisted

    restarted = ModelUsageReader(config, reader)
    with monkeypatch.context() as patch:
        patch.setattr(restarted, "_sessions", lambda: pytest.fail("preview scanned the task DB"))
        preview = await restarted.read(prefer_cached=True)
        assert preview.stale and preview.periods == first.periods
    with monkeypatch.context() as patch:
        patch.setattr("nyanpasu.transcript.usage_cache.open_regular_file", lambda *_: pytest.fail("reopened log"))
        assert await restarted.read() == first
        patch.setattr("nyanpasu.transcript.usage.UsageWindow.adjust", lambda *_: pytest.fail("recounted stable log"))
        assert await restarted.read() == first

    seen = []
    original = usage_logs.records

    def track(lines, marker):
        for record in original(lines, marker):
            seen.append(record["type"])
            yield record

    monkeypatch.setattr(usage_logs, "records", track)
    append("event_msg", type="token_count", info={"total_token_usage": {"input_tokens": 22}})
    second = await restarted.read()
    assert (second.periods.all_time.input_tokens, second.periods.all_time.calls) == (22, 2)
    assert seen == ["event_msg"]

    # An explicit response supersedes the cumulative snapshots for the entire turn.
    append("token_usage_record", thread_id=SESSION, response_id="a", usage={"input_tokens": 20})
    replaced = await restarted.read()
    assert (replaced.periods.last_24h.input_tokens, replaced.periods.last_24h.calls) == (20, 1)
    append("token_usage_record", thread_id=SESSION, response_id="a", usage={"input_tokens": 20})
    append("turn_context", turn_id="turn", model="gpt-6.3-astra")
    updated = await ModelUsageReader(config, reader).read()
    assert seen == ["event_msg", "token_usage_record", "token_usage_record", "turn_context"]
    assert updated.periods.all_time.calls == 1
    assert updated.periods.last_24h.by_model[0].model == "gpt-6.3-astra"
    assert updated.periods.all_time.cost_usd == pytest.approx(0.00016)


@pytest.mark.anyio
async def test_usage_invalidates_rewritten_archived_and_removed_logs(usage_history):
    config, reader, log, append, _ = usage_history
    usage = ModelUsageReader(config, reader)
    append("token_usage_record", thread_id=SESSION, response_id="first", usage={"input_tokens": 5})
    assert (await usage.read()).periods.last_24h.input_tokens == 5
    # Rewriting the same inode with a larger file must not be mistaken for an append.
    log.write_bytes(
        log.read_bytes().replace(b'"first"', b'"different"').replace(b'"input_tokens": 5', b'"input_tokens": 88')
    )
    assert (await usage.read()).periods.last_24h.input_tokens == 88
    archive = log.parent.parent / "archived_sessions" / (log.name + ".zst")
    archive.parent.mkdir()
    archive.write_bytes(zstd.compress(log.read_bytes()))
    log.unlink()
    assert (await usage.read()).periods.last_24h.input_tokens == 88
    archive.unlink()
    missing = await usage.read()
    assert missing.unavailable_sessions == 1
    assert missing.latest_at is None and missing.periods.all_time.calls == 0
    assert missing.periods.last_24h.by_model == []
    assert missing.periods.last_24h.top_sessions == []
    assert missing.periods.last_24h.cost_usd is None


@pytest.mark.anyio
async def test_usage_moves_only_due_sessions_across_window_edges(usage_history, monkeypatch):
    config, reader, _, append, now = usage_history
    for i, age in enumerate([1, 3600, 86400, 7 * 86400, 30 * 86400, -10]):
        append("token_usage_record", age=age, thread_id=SESSION, response_id=str(i), usage={"input_tokens": 10})
    usage = ModelUsageReader(config, reader)
    initial = await usage.read()
    assert initial.periods.last_24h.calls == 3
    assert initial.periods.last_24h.cost_buckets[-1].calls == 2
    for elapsed in (1, 10, 11, 3600, 86401, 31 * 86400):
        monkeypatch.setattr("nyanpasu.transcript.usage.time", lambda elapsed=elapsed: now.timestamp() + elapsed)
        incremental = await usage.read()
        rebuilt = await ModelUsageReader(config, reader).read()
        assert incremental == rebuilt
        assert incremental.periods.all_time.calls == 6
    assert incremental.periods.last_30d.calls == 0


def test_agy_compaction_uses_the_preceding_planner_model_when_missing():
    def step(kind: str, **fields) -> bytes:
        record = {"type": kind, "created_at": "2026-12-15T15:01:32Z", "input_tokens": 100, **fields}
        return (json.dumps(record) + "\n").encode()

    neon, carbon = "gemini-4-neon-xhigh", "gemini-4-carbon-high"
    steps = [
        step("CHECKPOINT"),
        step("PLANNER_RESPONSE", model=neon),
        step("CHECKPOINT", cache_read_tokens=20, output_tokens=5),
        step("CHECKPOINT", model=carbon),
        step("CHECKPOINT"),
        step("PLANNER_RESPONSE", model=carbon),
        step("CHECKPOINT"),
        step("PLANNER_RESPONSE"),
    ]
    calls = list(agy_calls(steps))
    assert [call.model for call in calls] == [None, neon, neon, carbon, neon, carbon, carbon, None]
    state = usage_logs.AgyLog()
    agy_calls(steps[:2], state)
    restored = usage_logs.AgyLog.model_validate_json(state.model_dump_json(exclude_defaults=True))
    assert list(agy_calls(steps[2:], restored)) == calls
    checkpoint = calls[2]
    assert estimate_api_cost(checkpoint.provider, checkpoint.model, checkpoint.tokens) == pytest.approx(0.000378)


def test_estimated_api_cost_uses_provider_rates_and_openai_prompt_size():
    usage = ModelUsageTotals(
        input_tokens=272_000, cached_input_tokens=260_000, cache_write_tokens=1_000, output_tokens=1_000
    )
    assert estimate_api_cost("openai", "gpt-6.2-sol", usage) == pytest.approx(0.0605)
    long_prompt = usage.model_copy(update={"input_tokens": 272_001})
    assert estimate_api_cost("openai", "gpt-6.2-sol", long_prompt) == pytest.approx(0.116004)
    assert estimate_api_cost("openai", "gpt-6.3-astra", usage) == pytest.approx(0.242)
    assert estimate_api_cost("openai", "gpt-6.3-astra", long_prompt) == pytest.approx(0.464016)
    assert estimate_api_cost("deepseek", "deepseek-flash", usage) == pytest.approx(0.00636)
    assert estimate_api_cost("agy", "gemini-4-carbon-medium", long_prompt) == pytest.approx(0.120004)
    assert estimate_api_cost("agy", "gemini-helium-high", usage) == pytest.approx(0.045)
    assert estimate_api_cost("agy", "gemini-4-hydrogen-xhigh", usage) == pytest.approx(0.045)
    assert estimate_api_cost("agy", "gemini-4-neon", usage) == pytest.approx(0.09)
    assert estimate_api_cost("agy", "gemini-pro-orchestrator-neon", usage) is None
    assert estimate_api_cost("agy", "gemini-4-neon-preview", usage) is None
    assert estimate_api_cost("proxy", "gpt-6.2-sol", usage) is None
    assert estimate_api_cost("openai", "unknown-model", usage) is None


@pytest.mark.anyio
async def test_profile_attributes_cached_native_calls_to_reused_turns(usage_history):
    config, _, log, append, now = usage_history
    store = StateStore(config.db_path)
    # Reusing a thread must not repeat the old turn's cumulative snapshot or responses.
    append("event_msg", type="token_count", info={"total_token_usage": {"input_tokens": 200}})
    for _ in range(2):
        append(
            "token_usage_record",
            thread_id=SESSION,
            turn_id="turn",
            response_id="first",
            usage={"input_tokens": 125, "cached_input_tokens": 100, "output_tokens": 7},
        )
    task = store.task_request("task")
    store.record_task(task.model_copy(update={"task_id": "follow-up"}))
    store.bind_task_execution("follow-up", SESSION, "second")
    append("turn_context", turn_id="second", model="gpt-6.2-sol")
    append("event_msg", type="token_count", info={"total_token_usage": {"input_tokens": 212, "output_tokens": 3}})
    append("token_usage_record", thread_id=SESSION, turn_id="other", response_id="other", usage={"input_tokens": 999})
    async with AsyncClient(transport=ASGITransport(app=create_app(config)), base_url="http://test") as client:
        path = f"/api/sessions/{SESSION}/profile"
        await client.get("/api/model-usage")
        response = await client.get(path)
        assert "private response" not in response.text and "private instructions" not in response.text
        first, second = response.json()["streams"]
        (call,) = first["calls"]
        assert (call["at"], call["turn"], call["input_tokens"], call["cached_input_tokens"], call["output_tokens"]) == (
            now.timestamp(),
            1,
            125,
            100,
            7,
        )
        assert call["cost_usd"] == pytest.approx(0.00013)
        (legacy,) = second["calls"]
        assert (legacy["turn"], legacy["input_tokens"], legacy["output_tokens"]) == (1, 12, 3)
        store.bind_task_execution("follow-up", SESSION, "third")
        append(
            "token_usage_record", thread_id=SESSION, turn_id="third", response_id="another", usage={"input_tokens": 66}
        )
        updated = (await client.get(path)).json()["streams"]
        assert sorted((c["turn"], c["input_tokens"]) for c in updated[1]["calls"]) == [(1, 12), (2, 66)]
        assert updated[0]["calls"] == first["calls"]
        log.unlink()
        missing = (await client.get(path)).json()["streams"]
        assert all(s["calls"] == [] for s in missing)
        assert len(missing[1]["turns"]) == 2


@pytest.mark.anyio
async def test_profile_timestamp_usage_respects_waits_and_turn_boundaries(tmp_path):
    home = tmp_path / "claude"
    config = NyanpasuConfig(
        state_dir=tmp_path / "state",
        backends={
            "claude": {"driver": "claude-code", "process": {"env": {"CLAUDE_CONFIG_DIR": str(home)}}},
            "codex": {"driver": "codex"},
        },
    )
    store = StateStore(config.db_path)
    store.record_task(
        AgentTask(
            task_id="review",
            context_key="demo",
            action=TaskAction.RUN,
            prompt="fixture",
            execution=config.resolve_execution(override=ExecutionOverride(backend="claude")),
        )
    )
    store.mark_task_running("review", None)
    store.bind_task_execution("review", SESSION, "first", "claude")
    store.bind_task_execution("review", SESSION, "second", "claude")
    with store._connect() as conn:
        conn.execute("UPDATE task_turns SET started_at=CASE turn_id WHEN 'first' THEN 100 ELSE 150 END")
        conn.execute("UPDATE task_runs SET created_at=90,updated_at=180,status='completed'")
        conn.execute("DELETE FROM task_transitions")
        conn.executemany(
            "INSERT INTO task_transitions(task_id,at,phase) VALUES('review',?,?)",
            [(90, "running"), (120, "waiting"), (145, "running"), (180, "completed")],
        )
    write_session(
        home,
        [
            {
                "type": "assistant",
                "sessionId": SESSION,
                "timestamp": datetime.fromtimestamp(t, UTC).isoformat(),
                "message": {"id": str(t), "usage": {"input_tokens": t}},
            }
            for t in [80, 105, 130, 147, 150, 172, 200]
        ],
    )
    async with AsyncClient(transport=ASGITransport(app=create_app(config)), base_url="http://test") as client:
        (stream,) = (await client.get(f"/api/sessions/claude:{SESSION}/profile")).json()["streams"]
    assert [(c["turn"], c["input_tokens"]) for c in stream["calls"]] == [(1, 105), (2, 150), (2, 172)]


@pytest.mark.anyio
async def test_profile_agy_uses_native_turn_ids_across_same_second_and_cached_appends(tmp_path):
    from nyanpasu.agy import TURN_PREFIX
    from nyanpasu.transcript.agy import transcript_path
    from nyanpasu.transcript.usage_cache import usage_cache

    config = NyanpasuConfig(
        state_dir=tmp_path / "state",
        backends={"codex": {"driver": "codex"}, "agy": {"driver": "agy", "process": {"env": {"HOME": str(tmp_path)}}}},
    )
    store = StateStore(config.db_path)
    log = tmp_path / ".gemini" / "antigravity-cli" / transcript_path(SESSION)
    log.parent.mkdir(parents=True)
    store.record_task(
        AgentTask(
            task_id="review",
            context_key="test",
            action=TaskAction.RUN,
            prompt="demo",
            execution=config.resolve_execution(override=ExecutionOverride(backend="agy")),
        )
    )

    # The native CLI timestamps both responses at the start of the same second.
    def append(kind, index, **fields):
        with log.open("a") as f:
            f.write(json.dumps(dict(type=kind, created_at="2026-12-15T15:01:32Z", step_index=index, **fields)) + "\n")

    store.bind_task_execution("review", SESSION, "0", "agy")
    store.bind_task_execution("review", SESSION, SESSION, "agy")
    append("USER_INPUT", 0, content="legacy")
    append("PLANNER_RESPONSE", 1, input_tokens=17)
    append("USER_INPUT", 2, content=f"{TURN_PREFIX}{SESSION} -->\nprivate instructions")
    async with AsyncClient(transport=ASGITransport(app=create_app(config)), base_url="http://test") as client:

        async def totals():
            response = await client.get(f"/api/sessions/agy:{SESSION}/profile")
            return [(c["turn"], c["input_tokens"]) for c in response.json()["streams"][0]["calls"]]

        assert await totals() == [(1, 17)]
        append("CHECKPOINT", 3, input_tokens=2, cache_read_tokens=50)
        assert await totals() == [(1, 17), (2, 52)]
        with usage_cache(config.state_dir / "model-usage.sqlite3") as conn:
            row = conn.execute("SELECT state FROM logs WHERE driver='agy'").fetchone()
            assert "private instructions" not in row[0]
            conn.execute("UPDATE logs SET state=? WHERE driver='agy'", ('{"calls":[]}',))
        assert await totals() == [(1, 17), (2, 52)]
