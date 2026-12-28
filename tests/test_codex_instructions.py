from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys

import pytest

from nyanpasu.codex import CodexAppServerBackend, _compacted_instructions
from nyanpasu.config import CodexBackendConfig, NyanpasuConfig, ProcessConfig
from nyanpasu.models import AgentTask, TaskAction
from nyanpasu.targets import ExecutionTarget

if sys.version_info >= (3, 14):
    from compression import zstd
else:
    from backports import zstd


@pytest.fixture
async def codex_responses(tmp_path):
    """Exercise the real app-server against a local Responses endpoint, without credentials or inference."""
    binary = os.environ.get("NYANPASU_TEST_CODEX") or shutil.which("codex")
    if binary is None:
        pytest.skip("Install Codex or set NYANPASU_TEST_CODEX to test its prompt delivery")
    requests = []

    async def respond(reader, writer):
        headers = (await reader.readuntil(b"\r\n\r\n")).decode().split("\r\n")
        headers = dict(line.lower().split(": ", 1) for line in headers[1:] if ": " in line)
        body = await reader.readexactly(int(headers["content-length"]))
        if headers.get("content-encoding") == "zstd":
            body = zstd.decompress(body)
        requests.append(json.loads(body))
        message = {
            "type": "message",
            "id": "msg_fixture",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": "done", "annotations": []}],
        }
        events = [
            {"type": "response.created", "response": {"id": "resp_fixture", "status": "in_progress", "output": []}},
            {"type": "response.output_item.added", "output_index": 0, "item": message},
            {"type": "response.output_item.done", "output_index": 0, "item": message},
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_fixture",
                    "status": "completed",
                    "output": [message],
                    "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                },
            },
        ]
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n")
        for event in events:
            writer.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    async with await asyncio.start_server(respond, "127.0.0.1", 0) as server:
        native_home = tmp_path / "codex"
        native_home.mkdir()
        overrides = {
            "model_provider": "fixture",
            "model_providers.fixture.name": "Fixture",
            "model_providers.fixture.base_url": f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1",
            "model_providers.fixture.wire_api": "responses",
            "model_providers.fixture.requires_openai_auth": False,
            "model_providers.fixture.supports_websockets": False,
            "check_for_update_on_startup": False,
        }
        command = [binary]
        for key, value in overrides.items():
            command.extend(("-c", f"{key}={json.dumps(value)}"))
        config = NyanpasuConfig(
            state_dir=tmp_path,
            backends={
                "codex": CodexBackendConfig(
                    process=ProcessConfig(
                        command=tuple(command),
                        env={"CODEX_HOME": str(native_home), "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"},
                    )
                )
            },
        )
        execution = ExecutionTarget(
            backend="codex", driver="codex", model="gpt-6.1-sol", reasoning="low", turn_timeout_seconds=15
        )

        yield config, execution, requests


def _developer_text(request):
    return "\n".join(
        part.get("text", "")
        for item in request["input"]
        if item.get("role") == "developer"
        for part in item.get("content", [])
    )


@pytest.mark.anyio
async def test_followup_restores_archived_native_history(tmp_path, codex_responses):
    config, execution, requests = codex_responses
    first = CodexAppServerBackend(config)
    try:
        original = await first.run_turn(
            cwd=tmp_path, thread_id=None, prompt="Investigate the first case.", execution=execution
        )
        await first.archive(original.thread_id)
        assert list(first.native_home.glob(f"archived_sessions/*{original.thread_id}*"))
    finally:
        await first.close()
    second = CodexAppServerBackend(config)
    try:
        await second.ensure_unarchived(original.thread_id)
        await second.ensure_unarchived(original.thread_id)  # Retry after restoring, before binding the turn.
        resumed = await second.run_turn(
            cwd=tmp_path, thread_id=original.thread_id, prompt="What about the second case?", execution=execution
        )
        assert resumed.thread_id == original.thread_id and resumed.turn_id != original.turn_id
        text = json.dumps(requests[-1]["input"])
        assert "Investigate the first case." in text and "What about the second case?" in text
        await second.archive(resumed.thread_id)
    finally:
        await second.close()


@pytest.mark.anyio
async def test_resumed_task_restores_original_context_only_after_compaction(tmp_path, codex_responses):
    config, execution, requests = codex_responses
    (tmp_path / "AGENTS.md").write_text("Use the workspace conventions.")
    task = AgentTask(
        task_id="task-a",
        action=TaskAction.RUN,
        context_key="context",
        prompt="Return done.",
        developer_instructions="Follow the current review workflow.\n" * 800,
    )
    role = task.role_instructions
    original = "Authorized memory summaries: revision one\n" * 150
    control_text = "Nyanpasu task control: use the private client."
    instructions = role + "\n" + control_text + "\n" + original
    thread_id = None
    for index in range(4):
        control = tmp_path / f"control-{index}.json"
        control.write_text("{}")
        backend = CodexAppServerBackend(config, control_file=control)
        try:
            result = await backend.run_turn(
                cwd=tmp_path,
                prompt="Return done.",
                thread_id=thread_id,
                developer_instructions=instructions if index == 0 else "",
                execution=execution,
            )
        finally:
            await backend.close()
            control.unlink()
        assert result.final_message == "done"
        thread_id = result.thread_id
        developer_text = _developer_text(requests[-1])
        if index < 2:
            assert json.dumps(requests[-1]["input"]).count("Use the workspace conventions.") == 1
            assert "Use the workspace conventions." not in developer_text
        assert developer_text.count(instructions) == 1
        assert developer_text.count(original) == 1
        assert developer_text.count(control_text) == 1
        assert str(control) not in developer_text

        if index == 1:
            # Replay the compaction shape observed in Relax #688: the replacement
            # history no longer contains the previously injected developer messages.
            (rollout,) = backend.native_home.glob(f"sessions/**/rollout-*{thread_id}.jsonl")
            last = json.loads(rollout.read_text().splitlines()[-1])
            compacted = {
                "timestamp": last["timestamp"],
                "ordinal": last.get("ordinal", 0) + 1,
                "type": "compacted",
                "payload": {"message": "Fixture summary", "replacement_history": []},
            }
            with rollout.open("a") as stream:
                stream.write(json.dumps(compacted) + "\n")
    assert len(requests) == 4


def test_compaction_restores_only_missing_sections_of_older_sessions(tmp_path):
    path = tmp_path / "rollout.jsonl"
    prefix = "Nyanpasu task context key "
    sections = {k: f"{prefix}{k}\n\ncurrent" for k in ("instructions", "memory", "control")}

    def message(text):
        return {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": text}]}

    def record(kind, payload):
        with path.open("a") as f:
            print(json.dumps({"type": kind, "payload": payload}), file=f)

    record("response_item", message("Nyanpasu task context old instructions\n\nstale"))
    record("response_item", message("Nyanpasu task context old memory\n\nstale"))
    for text in sections.values():
        record("response_item", message(text))
    record("response_item", {"type": "function_call_output", "output": "z" * (4 * 1024 * 1024)})
    assert not _compacted_instructions(tmp_path, path)
    record("compacted", {"replacement_history": [message(sections["control"])]})
    assert _compacted_instructions(tmp_path, path) == [sections["instructions"], sections["memory"]]
    record("response_item", message(sections["instructions"]))
    assert _compacted_instructions(tmp_path, path) == [sections["memory"]]
    record("event_msg", {"type": "thread_rolled_back"})
    assert not _compacted_instructions(tmp_path, path)
