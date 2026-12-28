from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID

import anyio.to_thread as to_thread

from nyanpasu.agy import TURN_PREFIX
from nyanpasu.environment import agy_home
from nyanpasu.redaction import redact
from nyanpasu.safe_files import open_regular_file
from nyanpasu.transcript.content import content
from nyanpasu.transcript.history import HistoryItem, HistoryTurn, SessionHistory, SessionMetadata
from nyanpasu.transcript.instructions import instruction_item
from nyanpasu.transcript.models import EntryUpdate

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping


def transcript_path(thread_id: str) -> Path:
    return Path("brain") / str(UUID(thread_id)) / ".system_generated/logs/transcript_full.jsonl"


class AgyHistorySource:
    def __init__(self, env: Mapping[str, str]):
        self.root = agy_home(env)

    def _steps(self, thread_id: str) -> Iterator[dict]:
        with open_regular_file(self.root, transcript_path(thread_id)) as stream:
            for line in stream:
                if not line.endswith(b"\n"):
                    break  # The CLI is still appending the last step.
                step = json.loads(line)
                if not isinstance(step, dict) or type(step.get("step_index")) is not int:
                    raise ValueError("Invalid agy transcript step")
                yield step

    async def read_metadata(self, thread_id: str) -> SessionMetadata:
        return await to_thread.run_sync(agy_metadata, thread_id, self._steps(thread_id))

    async def read_session(self, thread_id: str) -> SessionHistory:
        return await to_thread.run_sync(self._read, thread_id)

    def _read(self, thread_id: str) -> SessionHistory:
        steps = list(self._steps(thread_id))
        return SessionHistory(metadata=agy_metadata(thread_id, steps), turns=tuple(agy_turns(steps)))


def agy_metadata(thread_id: str, steps: Iterable[dict]) -> SessionMetadata:
    created = updated = model = None
    for step in steps:
        updated = step.get("created_at") or updated
        created = created or updated
        model = step.get("model") or model
    return SessionMetadata(id=thread_id, backend="agy", model=redact(model), created_at=created, updated_at=updated)


# Older sessions stored the instruction block in USER_INPUT.
INSTRUCTIONS_START = "<nyanpasu_instructions>\n"
INSTRUCTIONS_END = "\n</nyanpasu_instructions>\n\n"


def user_request(text: str, step_id: str) -> tuple[str, str, str]:
    if not isinstance(text, str):
        raise ValueError("Invalid agy user input")
    if text.startswith("<USER_REQUEST>\n") and "\n</USER_REQUEST>" in text:
        text = text.removeprefix("<USER_REQUEST>\n").rpartition("\n</USER_REQUEST>")[0]
    turn_id = step_id
    if text.startswith(TURN_PREFIX):
        identity, _, text = text.removeprefix(TURN_PREFIX).partition(" -->\n")
        turn_id = str(UUID(identity))
    if text.startswith(INSTRUCTIONS_START):
        instructions, separator, prompt = text.removeprefix(INSTRUCTIONS_START).partition(INSTRUCTIONS_END)
        if separator:
            return turn_id, instructions, prompt
    return turn_id, "", text


def agy_turns(steps: list[dict]) -> Iterator[HistoryTurn]:
    if not steps:
        return
    items: list[HistoryItem] = []
    turn_id = str(steps[0]["step_index"])
    index = 0
    while index < len(steps):
        step = steps[index]
        index += 1
        kind = step.get("type")
        identity = str(step["step_index"])
        timestamp = step.get("created_at")
        text = step.get("content", "")
        error = step.get("error")
        state = "failed" if error or step.get("status") == "ERROR" else "recorded"
        if kind == "USER_INPUT":
            input_turn, instructions, text = user_request(text, identity)
            if items and input_turn != turn_id:
                yield HistoryTurn(id=turn_id, items=tuple(items))
                items = []
            turn_id = input_turn
            if instructions:
                items.append(
                    instruction_item(
                        f"{identity}:instructions",
                        instructions,
                        title="Injected instructions · Nyanpasu",
                        raw={"type": "instructions", "text": instructions},
                        recorded_at=timestamp,
                    )
                )
            items.append(message_item(step, "input", "User message", text, state))
        elif kind == "PLANNER_RESPONSE":
            if thinking := step.get("thinking"):
                items.append(message_item(step, "reasoning", "Thinking", thinking, state))
            if text:
                items.append(message_item(step, "message", "Assistant message", text, state))
            # Calls have no ID. Their native results immediately follow the planner step in call order.
            calls = step.get("tool_calls", [])
            if not isinstance(calls, list):
                raise ValueError("Invalid agy tool calls")
            for number, call in enumerate(calls):
                result = None
                if index < len(steps) and steps[index].get("type") == "GENERIC":
                    result = steps[index]
                    index += 1
                items.append(tool_item(f"{identity}:tool:{number}", call, result, timestamp))
        else:
            entry_kind, title = {
                "CHECKPOINT": ("compaction", "Context compaction"),
                "SYSTEM_MESSAGE": ("runtime", "System notice"),
                "ERROR_MESSAGE": ("runtime", "Antigravity error"),
            }.get(kind, ("unknown", str(kind)))
            items.append(message_item(step, entry_kind, title, error or text or step, state))
    if items:
        yield HistoryTurn(id=turn_id, items=tuple(items))


def message_item(step: dict, kind: str, title: str, value: object, state: str) -> HistoryItem:
    safe = redact(value)
    return HistoryItem(
        id=f"{step['step_index']}:{kind}",
        presentation=EntryUpdate(
            kind=kind,
            title=title,
            state=state,
            blocks=[content("text", "markdown", safe)],
            phase="final_answer" if kind == "message" and not step.get("tool_calls") else None,
        ),
        raw={"step_index": step["step_index"], "type": step.get("type"), kind: safe},
        redacted=safe != value,
        recorded_at=step.get("created_at"),
    )


def tool_item(identity: str, call: dict, result: dict | None, timestamp: str | None) -> HistoryItem:
    if not isinstance(call, dict) or not isinstance(call.get("name"), str):
        raise ValueError("Invalid agy tool call")
    raw = {"call": call, "result": result}
    safe = redact(raw)
    name, args = safe["call"]["name"], safe["call"].get("args", {})
    blocks = [content("arguments", "json", args)]
    state = "running"
    if output := safe["result"]:
        state = {"DONE": "completed", "ERROR": "failed"}.get(output.get("status"), "running")
        if "content" in output:
            blocks.append(content("output", "combined_output", output["content"]))
        if "error" in output:
            blocks.append(content("error", "error", output["error"]))
    return HistoryItem(
        id=identity,
        presentation=EntryUpdate(
            kind="collaboration" if name == "invoke_subagent" else "tool",
            title=name,
            tool_name=name,
            state=state,
            blocks=blocks,
            command=args.get("CommandLine") if name == "run_command" and isinstance(args, dict) else None,
        ),
        raw=safe,
        redacted=safe != raw,
        recorded_at=timestamp,
    )
