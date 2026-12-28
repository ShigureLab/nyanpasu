from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call

import pytest

from nyanpasu.agent import AgentService
from nyanpasu.agy import AgyBackend, AgyClient, system_rules
from nyanpasu.backends import Backends
from nyanpasu.config import NyanpasuConfig
from nyanpasu.models import DEFAULT_INSTRUCTIONS, AgentTask, TaskAction
from nyanpasu.targets import ExecutionOverride
from nyanpasu.transcript.agy import AgyHistorySource
from nyanpasu.transcript.queries import TranscriptReader
from nyanpasu.transcript.usage import ModelUsageReader

SESSION = "5fcc583c-8b4d-4034-9372-2e1f44e56ad6"
OTHER = "096b9ea7-76a3-4e42-aba6-1fcef01ac06c"
SECRET = "AIza" + "z" * 35


def transcript(home, session=SESSION):
    return home / ".gemini/antigravity-cli/brain" / session / ".system_generated/logs/transcript_full.jsonl"


@pytest.mark.anyio
async def test_named_backend_runs_and_resumes_native_conversation_after_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "provided")
    monkeypatch.setenv("NYANPASU__SERVER__TOKEN", "admin")
    config = NyanpasuConfig.model_validate(
        {
            "state_dir": tmp_path / "state",
            "backends": {
                "google": {
                    "driver": "agy",
                    "process": {
                        "command": [
                            sys.executable,
                            str(Path(__file__).with_name("agy_server.py")),
                            SESSION,
                            "--sandbox",
                        ],
                        "env": {"HOME": str(tmp_path)},
                        "pass_env": ["GEMINI_API_KEY", "NYANPASU__SERVER__TOKEN"],
                    },
                    "defaults": {"model": "local"},
                },
            },
            "tasks": {"defaults": {"execution": "google:high", "limits": {"turn_timeout_seconds": 25}}},
            "memory": {"enabled": False},
        }
    )
    turn_ids = []
    for n in range(2):
        agent = AgentService(config)
        try:
            task = AgentTask(
                task_id=f"task{n}",
                action=TaskAction.RUN,
                context_key="same",
                developer_instructions=f"role {n}",
                prompt=f"work\n第 {n} 轮",
            )
            answer = await agent.run_now(task)
            assert (answer.backend, answer.thread_id, answer.final_message) == ("google", SESSION, "done")
            assert answer.turn_id and answer.turn_id not in turn_ids
            turn_ids.append(answer.turn_id)
            assert [row["turn_id"] for row in agent.store.task_turns(task.task_id)] == [answer.turn_id]
        finally:
            await agent.shutdown()

    backends = Backends(config)
    await backends.archive_sessions({("google", SESSION): True})
    reader = TranscriptReader(config.db_path, backends.source)
    detail = await reader.session("google:" + SESSION)
    assert detail["runtime"]["model"] == "gemini-4-neon-high" and detail["runtime"]["backend"] == "google"
    snapshot = await reader.snapshot("google:" + SESSION)
    assert [turn["id"] for turn in snapshot.turns] == turn_ids
    assert [e.task_id for e in snapshot.entries] == ["task0"] * 3 + ["task1"] * 3
    assert [e.kind for e in snapshot.entries] == ["instructions", "input", "message"] * 2
    for n in range(2):
        assert snapshot.entries[3 * n].blocks[0].preview.startswith(f"{DEFAULT_INSTRUCTIONS}\n\nrole {n}")
        assert snapshot.entries[3 * n + 1].blocks[0].preview == f"work\n第 {n} 轮"

    usage = await ModelUsageReader(config, reader).read()
    assert usage.unavailable_sessions == 0
    totals = usage.periods.all_time
    assert (totals.calls, totals.input_tokens, totals.cached_input_tokens, totals.output_tokens) == (2, 90, 10, 6)
    assert usage.periods.last_24h.by_model[0].model == "gemini-4-neon-high"
    assert totals.priced_calls == 2 and totals.cost_usd == pytest.approx(0.0003315)


@pytest.mark.anyio
async def test_schema_retries_bind_all_native_turns_and_use_structured_result(tmp_path):
    script = tmp_path / "fake.py"
    script.write_text("""
import json, sys
from pathlib import Path
rules = Path(sys.argv[sys.argv.index("--add-dir")+1]) / ".agents/rules/nyanpasu-0000.md"
assert rules.read_text().endswith("Private instructions")
assert json.loads(sys.argv[sys.argv.index("--json-schema")+1]) == {"type":"object"}
assert "--model" not in sys.argv and "--effort" not in sys.argv
assert json.loads(sys.stdin.read()) == {"event":"user","message":{"content":"hello"}}
session = sys.argv[1]
print(json.dumps({"event":"init","conversation_id":session}))
for index in (0, 0, 2):
    print(json.dumps({"event":"step_update","step_update":{"conversation_id":session,"step_type":"user_input","step_index":index}}))
print(json.dumps({"event":"result","result":{"conversation_id":session,"status":"SUCCESS","response":"prose","structured_output":{"ok":True}}}))
""")
    config = NyanpasuConfig.model_validate(
        {
            "state_dir": tmp_path,
            "backends": {"agy": {"driver": "agy", "process": {"command": [sys.executable, str(script), SESSION]}}},
            "tasks": {"defaults": {"execution": "agy"}},
        }
    )
    started = AsyncMock()
    async with Backends(config).turn("agy") as backend:
        result = await backend.run_turn(
            cwd=tmp_path,
            prompt="hello",
            developer_instructions="Private instructions",
            thread_id=None,
            execution=config.resolve_execution(),
            on_started=started,
            output_schema={"type": "object"},
        )
    assert started.await_args_list == [call(SESSION, None), call(SESSION, "0"), call(SESSION, "2")]
    assert result.turn_id == "2" and json.loads(result.final_message) == {"ok": True}


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("event", "code", "error"),
    [
        (None, 1, "without a result"),
        ({"status": "ERROR", "conversation_id": "", "error": f"sign in {SECRET}"}, 1, r"sign in \[REDACTED\]"),
        ({"status": "WAITING", "response": "partial"}, 0, "WAITING"),
        ({"status": "SUCCESS", "response": "partial"}, 3, "exit 3"),
        ({"status": "SUCCESS", "conversation_id": OTHER}, 0, "different conversation"),
        ({"status": "SUCCESS", "response": "{}"}, 0, "missing its structured output"),
    ],
)
async def test_invalid_terminal_results_do_not_complete_a_task(tmp_path, monkeypatch, event, code, error):
    async def respond(*args, received, **kwargs):
        if event and event["status"] != "ERROR":
            await received({"event": "init", "conversation_id": SESSION})
            await received(
                {
                    "event": "step_update",
                    "step_update": {"conversation_id": SESSION, "step_index": 0, "step_type": "user_input"},
                }
            )
        if event:
            await received({"event": "result", "result": {"conversation_id": SESSION, **event}})
        return code, ""

    config = NyanpasuConfig(state_dir=tmp_path)
    backend = AgyBackend(config)
    monkeypatch.setattr("nyanpasu.agy.JsonProcessRunner.run", respond)
    with pytest.raises(RuntimeError, match=error) as failure:
        await backend.run_turn(
            cwd=tmp_path,
            prompt="work",
            thread_id=None,
            execution=config.resolve_execution(override=ExecutionOverride(backend="agy")),
            output_schema={"type": "object"},
        )
    assert SECRET not in str(failure.value)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("reply", "error"),
    [
        ({"error": {"code": -32002, "message": f"bad key {SECRET}"}}, r"bad key \[REDACTED\]"),
        ({"result": {"stopReason": "max_tokens"}}, "max_tokens"),
        ({"result": {"stopReason": "cancelled"}}, "cancelled"),
        (None, "closed before answering"),
    ],
)
async def test_acp_partial_message_is_not_a_success(reply, error):
    async def events():
        update = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "partial"}}
        yield {"method": "session/update", "params": {"sessionId": SESSION, "update": update}}
        if reply:
            yield {"id": 1, **reply}

    client = AgyClient(Mock(drain=AsyncMock()), events())
    with pytest.raises(RuntimeError, match=error) as failure:
        await client.prompt(SESSION, "work")
    assert SECRET not in str(failure.value)


@pytest.mark.anyio
@pytest.mark.parametrize("followup", ["COMPLETE\nverified", "still blocked", "COMPLETE", None])
async def test_denied_tool_allows_one_continuation_in_the_same_session(tmp_path, monkeypatch, followup):
    config = NyanpasuConfig(state_dir=tmp_path)
    backend = AgyBackend(config)
    started = AsyncMock()
    writer = Mock(drain=AsyncMock())

    def chunk(text):
        update = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}
        return {"method": "session/update", "params": {"sessionId": SESSION, "update": update}}

    async def events():
        yield {"id": 1, "result": {}}
        yield {"id": 2, "result": {"sessionId": SESSION}}
        for number in (3, 4):
            if number == 3 or followup is None:
                yield chunk("progress before a blocked tool")
                options = [{"kind": "allow_once", "optionId": "yes"}, {"kind": "reject_once", "optionId": "no"}]
                yield {
                    "id": 99,
                    "method": "session/request_permission",
                    "params": {"sessionId": SESSION, "options": options, "toolCall": {"title": SECRET}},
                }
                response = json.loads(writer.write.call_args.args[0])
                assert response["id"] == 99
                assert response["result"]["outcome"] == {"outcome": "selected", "optionId": "no"}
            else:
                yield chunk(followup)
            yield {"id": number, "result": {"stopReason": "end_turn"}}

    async def interact(*args, exchange, **kwargs):
        await exchange(writer, events())
        return 0, ""

    monkeypatch.setattr("nyanpasu.agy.JsonProcessRunner.interact", interact)
    run = backend.run_turn(
        cwd=tmp_path,
        prompt="original task",
        thread_id=None,
        execution=config.resolve_execution(override=ExecutionOverride(backend="agy")),
        on_started=started,
    )
    if followup == "COMPLETE\nverified":
        result = await run
        assert result.final_message == "verified"
        assert result.turn_id == started.await_args_list[-1].args[1]
    else:
        with pytest.raises(PermissionError, match="permission denied") as failure:
            await run
        assert SECRET not in str(failure.value)

    messages = [json.loads(c.args[0]) for c in writer.write.call_args_list]
    prompts = [m["params"] for m in messages if m.get("method") == "session/prompt"]
    assert len(prompts) == started.await_count == 2
    assert started.await_args_list[0] != started.await_args_list[1]
    for p, binding in zip(prompts, started.await_args_list, strict=True):
        assert p["sessionId"] == binding.args[0] == SESSION
        assert binding.args[1] in p["prompt"][0]["text"]
    assert "original task" not in prompts[1]["prompt"][0]["text"]
    assert SECRET not in prompts[1]["prompt"][0]["text"]


@pytest.mark.anyio
async def test_empty_turn_without_permission_request_is_not_resubmitted():
    async def events():
        yield {"id": 1, "result": {"stopReason": "end_turn"}}

    client = AgyClient(Mock(drain=AsyncMock()), events())
    with pytest.raises(RuntimeError, match="without an assistant message"):
        await client.prompt(SESSION, "work")


@pytest.mark.anyio
async def test_acp_cancel_targets_the_active_session():
    waiting = asyncio.Event()

    async def events():
        waiting.set()
        await asyncio.Future()
        yield {}

    writer = Mock(drain=AsyncMock())
    task = asyncio.create_task(AgyClient(writer, events()).prompt(SESSION, "work"))
    await asyncio.wait_for(waiting.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert json.loads(writer.write.call_args.args[0]) == {
        "jsonrpc": "2.0",
        "method": "session/cancel",
        "params": {"sessionId": SESSION},
    }


@pytest.mark.anyio
async def test_resume_never_binds_another_conversation(tmp_path, monkeypatch):
    config = NyanpasuConfig(state_dir=tmp_path)
    request = AsyncMock(side_effect=[{"protocolVersion": 1}, {"sessionId": OTHER}])
    monkeypatch.setattr("nyanpasu.agy.AgyClient.request", request)

    async def interact(*args, exchange, **kwargs):
        await exchange(AsyncMock(), AsyncMock())

    monkeypatch.setattr("nyanpasu.agy.JsonProcessRunner.interact", interact)
    started = AsyncMock()
    with pytest.raises(RuntimeError, match="resumed a different conversation"):
        await AgyBackend(config).run_turn(
            cwd=tmp_path,
            prompt="continue",
            thread_id=SESSION,
            execution=config.resolve_execution(override=ExecutionOverride(backend="agy")),
            on_started=started,
        )
    started.assert_not_awaited()


@pytest.mark.anyio
async def test_transcript_pairs_calls_redacts_and_ignores_incomplete_tail(tmp_path):
    log = transcript(tmp_path)
    log.parent.mkdir(parents=True)
    steps = [
        {"type": "USER_INPUT", "content": "request"},
        {
            "type": "PLANNER_RESPONSE",
            "thinking": "plan",
            "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": "pwd"}},
                {"name": "read_file", "args": {"Path": "foo"}},
            ],
        },
        {"type": "GENERIC", "content": "/repo", "status": "DONE"},
        {"type": "GENERIC", "error": SECRET, "status": "ERROR"},
        {"type": "PLANNER_RESPONSE", "content": "done"},
        {"type": "USER_INPUT", "content": "next"},
        {"type": "SYSTEM_MESSAGE", "content": "Server restarted"},
        {"type": "ERROR_MESSAGE", "status": "DONE", "error": "API error (attempt 1)"},
        {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "ls"}}]},
    ]
    log.write_text("".join(json.dumps({"step_index": i, **s}) + "\n" for i, s in enumerate(steps)) + '{"step_index":')
    source = AgyHistorySource({"HOME": str(tmp_path)})
    session = await source.read_session(SESSION)
    assert [t.id for t in session.turns] == ["0", "5"]
    assert SECRET not in session.model_dump_json()
    first, second = session.turns
    assert [i.presentation.kind for i in first.items] == ["input", "reasoning", "tool", "tool", "message"]
    assert first.items[2].presentation.command == "pwd"
    assert first.items[2].presentation.blocks[-1].text == "/repo"
    assert first.items[3].redacted and first.items[3].presentation.state == "failed"
    assert [(i.presentation.kind, i.presentation.state) for i in second.items[1:]] == [
        ("runtime", "recorded"),
        ("runtime", "failed"),
        ("tool", "running"),
    ]
    other = transcript(tmp_path, OTHER)
    other.parent.mkdir(parents=True)
    other.symlink_to(log)
    with pytest.raises(OSError):
        await source.read_session(OTHER)
    with pytest.raises(ValueError):
        await source.read_session("../outside")


@pytest.mark.anyio
@pytest.mark.parametrize("accepted", [True, False])
async def test_steer_waits_for_the_latest_acp_reply_and_keeps_one_logical_turn(tmp_path, monkeypatch, accepted):
    config = NyanpasuConfig(state_dir=tmp_path)
    backend = AgyBackend(config)
    started = asyncio.Event()
    replies = asyncio.Queue()
    writes = asyncio.Queue()
    writer = Mock(drain=AsyncMock())
    writer.write.side_effect = lambda data: writes.put_nowait(json.loads(data))
    turns = []

    async def on_started(session, turn):
        turns.append(turn)
        assert await backend.steer_turn(session, turn, "during preparation")
        started.set()

    async def events():
        yield {"id": 1, "result": {}}
        yield {"id": 2, "result": {"sessionId": SESSION}}
        while True:
            yield await replies.get()

    async def interact(*args, exchange, **kwargs):
        await exchange(writer, events())
        return 0, ""

    def chunk(step, text):
        update = {"sessionUpdate": "agent_message_chunk", "messageId": step, "content": {"type": "text", "text": text}}
        replies.put_nowait({"method": "session/update", "params": {"sessionId": SESSION, "update": update}})

    monkeypatch.setattr("nyanpasu.agy.JsonProcessRunner.interact", interact)
    async with asyncio.timeout(5):
        task = asyncio.create_task(
            backend.run_turn(
                cwd=tmp_path,
                prompt="initial",
                thread_id=None,
                execution=config.resolve_execution(override=ExecutionOverride(backend="agy")),
                on_started=on_started,
            )
        )
        await started.wait()
        (turn,) = turns
        assert not await backend.steer_turn(OTHER, turn, "wrong session")
        assert not await backend.steer_turn(SESSION, OTHER, "wrong turn")
        first = [await writes.get() for _ in range(3)][-1]
        first_text = first["params"]["prompt"][0]["text"]
        assert first_text.endswith("initial\n\nduring preparation")
        steer = asyncio.create_task(backend.steer_turn(SESSION, turn, "follow up"))
        second = await writes.get()
        assert second["method"] == "session/prompt" and second["params"]["sessionId"] == SESSION
        second_text = second["params"]["prompt"][0]["text"]
        assert turn in second_text and second_text.endswith("follow up") and "initial" not in second_text
        if accepted:
            replies.put_nowait({"id": first["id"], "result": {"stopReason": "end_turn"}})
        else:
            replies.put_nowait({"id": second["id"], "error": {"message": "busy"}})
        assert await steer is accepted and not task.done()
        chunk("step-1", "initial answer")
        if accepted:
            chunk("step-3", "updated answer")
        replies.put_nowait({"id": (second if accepted else first)["id"], "result": {"stopReason": "end_turn"}})
        result = await task
        assert result.final_message == ("updated answer" if accepted else "initial answer")
        assert turns == [result.turn_id]
        assert not await backend.steer_turn(SESSION, turn, "too late")

    if accepted:
        log = transcript(tmp_path)
        log.parent.mkdir(parents=True)
        log.write_text(
            "".join(
                json.dumps({"step_index": i, "type": "USER_INPUT", "content": value}) + "\n"
                for i, value in enumerate((first_text, second_text))
            )
        )
        session = await AgyHistorySource({"HOME": str(tmp_path)}).read_session(SESSION)
        assert [t.id for t in session.turns] == [turn]
        assert [i.presentation.blocks[0].text for i in session.turns[0].items] == [
            "initial\n\nduring preparation",
            "follow up",
        ]


def test_agy_rules_bound_utf8_bytes_escape_includes_and_expire():
    body = "文" * 18_000 + "@[file](path)"
    with system_rules(body) as flags:
        folder = Path(flags[1])
        chunks = [p.read_bytes() for p in sorted((folder / ".agents/rules").glob("*.md"))]
        assert len(chunks) == 3 and all(len(chunk) <= 24_000 for chunk in chunks)
        text = "".join(chunk.decode().removeprefix("---\ntrigger: always_on\n---\n") for chunk in chunks)
        assert "@[" not in text and text.replace("\u200b", "") == body
    assert not folder.exists()
