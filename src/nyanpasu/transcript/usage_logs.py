from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from nyanpasu.transcript.agy import user_request
from nyanpasu.transcript.models import ModelUsageTotals

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator


CODEX_USAGE = re.compile(rb'"type"\s*:\s*"(session_meta|turn_context|task_started|token_usage_record|token_count)"')
CLAUDE_USAGE = re.compile(rb'"type"\s*:\s*"assistant"')
AGY_USAGE = re.compile(rb'"type"\s*:\s*"(USER_INPUT|PLANNER_RESPONSE|CHECKPOINT)"')
CODEX_TOKEN_FIELDS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens")


@dataclass(frozen=True, slots=True)
class Call:
    timestamp: float
    model: str | None
    tokens: ModelUsageTotals
    provider: str | None = None
    turn_id: str | None = None


def number(record: dict, key: str) -> int:
    value = record.get(key)
    return value if type(value) is int and value >= 0 else 0


def token_use(input_tokens: int, cache_read: int, cache_write: int, output_tokens: int) -> ModelUsageTotals:
    cache_read = min(cache_read, input_tokens)
    return ModelUsageTotals(
        calls=1,
        cached_calls=int(cache_read > 0),
        input_tokens=input_tokens,
        cached_input_tokens=cache_read,
        cache_write_tokens=min(cache_write, input_tokens - cache_read),
        output_tokens=output_tokens,
    )


def records(lines: Iterable[bytes], marker: re.Pattern[bytes]) -> Iterator[dict[str, Any]]:
    for line in lines:
        if line.endswith(b"\n") and marker.search(line):
            record = json.loads(line)
            if isinstance(record, dict):
                yield record


def call_time(record: dict, key: str = "timestamp") -> float:
    timestamp = record.get(key)
    if not isinstance(timestamp, str):
        raise ValueError("Usage record has no timestamp")
    parsed = datetime.fromisoformat(timestamp)
    if parsed.tzinfo is None:
        raise ValueError("Usage timestamp has no timezone")
    return parsed.timestamp()


class CodexLog(BaseModel):
    turn: str | None = None
    model: str | None = None
    provider: str | None = None
    models: dict[str, str] = Field(default_factory=dict)
    explicit_turns: set[str | None] = Field(default_factory=set)
    response_ids: set[str] = Field(default_factory=set)
    explicit: list[tuple[str | None, Call]] = Field(default_factory=list)
    snapshots: list[tuple[str | None, Call]] = Field(default_factory=list)
    previous: dict[str, int] = Field(default_factory=lambda: dict.fromkeys(CODEX_TOKEN_FIELDS, 0))


def codex_calls(lines: Iterable[bytes], thread_id: str, state: CodexLog | None = None) -> Iterator[Call]:
    state = state or CodexLog()
    turn, model, provider, previous = state.turn, state.model, state.provider, state.previous
    for record in records(lines, CODEX_USAGE):
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        kind = record.get("type")
        if kind == "session_meta":
            if payload.get("id") != thread_id:
                raise ValueError("Codex rollout belongs to a different session")
            observed_provider = payload.get("model_provider")
            provider = observed_provider if isinstance(observed_provider, str) else None
        if kind == "turn_context":
            turn, observed_model = payload.get("turn_id"), payload.get("model")
            if isinstance(observed_model, str):
                model = observed_model
                if isinstance(turn, str):
                    state.models[turn] = model
        if kind == "event_msg" and payload.get("type") == "task_started":
            turn = payload.get("turn_id")
        if kind == "token_usage_record" and payload.get("thread_id") == thread_id:
            usage, response_id = payload.get("usage"), payload.get("response_id")
            if not isinstance(usage, dict):
                continue
            call_turn = payload.get("turn_id") or turn
            state.explicit_turns.add(call_turn)
            if isinstance(response_id, str):
                if response_id in state.response_ids:
                    continue
                state.response_ids.add(response_id)
            tokens = token_use(*(number(usage, key) for key in CODEX_TOKEN_FIELDS))
            if tokens.input_tokens or tokens.output_tokens:
                state.explicit.append((call_turn, Call(call_time(record), model, tokens, provider)))
        if kind == "event_msg" and payload.get("type") == "token_count":
            info = payload.get("info")
            total = info.get("total_token_usage") if isinstance(info, dict) else None
            if not isinstance(total, dict):
                continue
            counters = {key: number(total, key) for key in CODEX_TOKEN_FIELDS}
            delta = {key: max(0, counters[key] - previous[key]) for key in CODEX_TOKEN_FIELDS}
            if (
                counters["input_tokens"] + counters["output_tokens"]
                < previous["input_tokens"] + previous["output_tokens"]
            ):
                # Older CLIs could restart the cumulative counter after resuming a session.
                delta = counters
            previous = counters
            tokens = token_use(*(delta[key] for key in CODEX_TOKEN_FIELDS))
            if tokens.input_tokens or tokens.output_tokens:
                state.snapshots.append((turn, Call(call_time(record), model, tokens, provider)))

    state.turn, state.model, state.provider, state.previous = turn, model, provider, previous
    # Modern rollouts retain individual responses (including compaction), alongside
    # UI snapshots. A legacy turn only has cumulative counters.
    for call_turn, call in state.explicit:
        yield replace(
            call,
            model=state.models.get(call_turn, call.model) if call_turn is not None else call.model,
            turn_id=call_turn,
        )
    state.snapshots = [(turn, call) for turn, call in state.snapshots if turn not in state.explicit_turns]
    for call_turn, call in state.snapshots:
        yield replace(call, turn_id=call_turn)


class ClaudeLog(BaseModel):
    messages: dict[str, Call] = Field(default_factory=dict)


def claude_calls(lines: Iterable[bytes], thread_id: str, state: ClaudeLog | None = None) -> Iterable[Call]:
    calls = (state or ClaudeLog()).messages
    for record in records(lines, CLAUDE_USAGE):
        if record.get("type") != "assistant" or record.get("sessionId") != thread_id:
            continue
        message = record.get("message")
        if not isinstance(message, dict):
            continue
        message_id, usage = message.get("id"), message.get("usage")
        if not isinstance(message_id, str) or not isinstance(usage, dict):
            continue
        read = number(usage, "cache_read_input_tokens")
        write = number(usage, "cache_creation_input_tokens")
        tokens = token_use(number(usage, "input_tokens") + read + write, read, write, number(usage, "output_tokens"))
        if tokens.input_tokens or tokens.output_tokens:
            # Multiple streamed content blocks share a response ID and repeat its usage.
            timestamp = calls[message_id].timestamp if message_id in calls else call_time(record)
            model = message.get("model")
            calls[message_id] = Call(timestamp, model if isinstance(model, str) else None, tokens)
    return calls.values()


class AgyLog(BaseModel):
    turn_id: str | None = None
    planner_model: str | None = None
    calls: list[Call] = Field(default_factory=list)


def agy_calls(lines: Iterable[bytes], state: AgyLog | None = None) -> Iterable[Call]:
    state = state or AgyLog()
    for record in records(lines, AGY_USAGE):
        kind = record.get("type")
        if kind == "USER_INPUT":
            # AGY timestamps are rounded to seconds. The first response can predate
            # the scheduler's millisecond receipt even though it belongs to this turn.
            if type(record.get("step_index")) is not int:
                raise ValueError("Invalid agy user input step")
            state.turn_id, _, _ = user_request(record.get("content", ""), str(record["step_index"]))
            continue
        if kind not in {"PLANNER_RESPONSE", "CHECKPOINT"}:
            continue
        model = record.get("model")
        model = model if isinstance(model, str) and model else None
        if kind == "PLANNER_RESPONSE":
            state.planner_model = model
        elif model is None:
            # AGY records compaction tokens without a model. Estimate at the preceding planner's rate.
            model = state.planner_model
        # Per-step usage excludes cache reads from input and includes thinking in output.
        read = number(record, "cache_read_tokens")
        tokens = token_use(number(record, "input_tokens") + read, read, 0, number(record, "output_tokens"))
        if tokens.input_tokens or tokens.output_tokens:
            state.calls.append(Call(call_time(record, "created_at"), model, tokens, "agy", state.turn_id))
    return state.calls
