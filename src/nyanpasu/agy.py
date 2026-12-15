from __future__ import annotations

import asyncio
import contextlib
import json
from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from nyanpasu.config import AgyBackendConfig
from nyanpasu.environment import process_env
from nyanpasu.execution import ExecutionStarted, JsonProcessRunner
from nyanpasu.models import RunResult
from nyanpasu.redaction import redact

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from nyanpasu.config import NyanpasuConfig
    from nyanpasu.targets import ExecutionTarget

TURN_PREFIX = "<!-- nyanpasu-turn "
INSTRUCTIONS_START = "<nyanpasu_instructions>\n"
INSTRUCTIONS_END = "\n</nyanpasu_instructions>\n\n"
AFTER_PERMISSION_DENIAL = (
    "The last tool request was denied. Do not retry it, bypass the denial or repeat completed actions. "
    "Continue independent work under the original instructions. If a required step is blocked, "
    "do not publish or claim success. Explain what remains unverified. Only if the task is complete, "
    "put COMPLETE on a line by itself before your final answer."
)


class AgyBackend:
    """One Antigravity CLI process per turn, resumed by native conversation ID."""

    def __init__(self, config: NyanpasuConfig, name: str = "agy"):
        configured = config.backends[name]
        if not isinstance(configured, AgyBackendConfig):
            raise ValueError(f"backend {name} is not an Antigravity CLI backend")
        self.config = configured
        self.env = MappingProxyType(process_env(configured.process, cwd=config.state_dir, backend="agy"))
        self._runner = JsonProcessRunner()

    def runtime_info(self) -> dict:
        return self._runner.runtime_info()

    async def run_turn(
        self,
        *,
        cwd: Path,
        prompt: str,
        thread_id: str | None,
        execution: ExecutionTarget,
        developer_instructions: str = "",
        on_started: ExecutionStarted | None = None,
        output_schema: dict[str, Any] | None = None,
    ) -> RunResult:
        if thread_id is not None:
            thread_id = str(UUID(thread_id))
        # Antigravity appends system instructions permanently, including across resume.
        # Keep task-specific control and memory in the current input only.
        if developer_instructions:
            prompt = f"{INSTRUCTIONS_START}{developer_instructions}{INSTRUCTIONS_END}{prompt}"
        if output_schema is not None:
            return await self._structured_turn(
                cwd=cwd,
                prompt=prompt,
                thread_id=thread_id,
                execution=execution,
                on_started=on_started,
                output_schema=output_schema,
            )

        result = None

        async def exchange(writer: asyncio.StreamWriter, events: AsyncIterator[dict]) -> None:
            nonlocal result
            client = AgyClient(writer, events)
            await client.request("initialize", protocolVersion=1, clientCapabilities={})
            workspace = {"cwd": str(cwd), "mcpServers": []}
            if thread_id is None:
                session = await client.request("session/new", **workspace)
            else:
                session = await client.request("session/resume", sessionId=thread_id, **workspace)
            session_id = str(UUID(session["sessionId"]))
            if thread_id is not None and session_id != thread_id:
                raise RuntimeError("agy resumed a different conversation")
            for key, value in (("model", execution.model), ("thought_level", execution.reasoning)):
                if value is not None:
                    await client.request("session/set_config_option", sessionId=session_id, configId=key, value=value)
            # A denied request can end the prompt without a reply. Give the same
            # session one chance to finish independent work within the original timeout.
            for index, text in enumerate((prompt, AFTER_PERMISSION_DENIAL)):
                # ACP does not echo a user message ID. Bind each native input to its task.
                turn_id = str(uuid4())
                if on_started:
                    await on_started(session_id, turn_id)
                answer = await client.prompt(session_id, f"{TURN_PREFIX}{turn_id} -->\n{text}")
                if answer is None:
                    continue
                if index:
                    status, _, answer = answer.strip().partition("\n")
                    if status.strip() != "COMPLETE" or not answer.strip():
                        break
                result = RunResult(thread_id=session_id, turn_id=turn_id, final_message=answer)
                return
            raise PermissionError("agy tool permission denied; task completion unconfirmed, see the session transcript")

        returncode, stderr = await self._runner.interact(
            [*self.config.process.command, "acp"],
            cwd=cwd,
            env=self.env,
            timeout=execution.turn_timeout_seconds,
            exchange=exchange,
        )
        if returncode or result is None:
            raise RuntimeError(stderr or f"agy acp exited {returncode}")
        return result

    async def _structured_turn(
        self,
        *,
        cwd: Path,
        prompt: str,
        thread_id: str | None,
        execution: ExecutionTarget,
        on_started: ExecutionStarted | None,
        output_schema: dict[str, Any],
    ) -> RunResult:
        # Only print mode exposes native JSON Schema enforcement.
        argv = [
            *self.config.process.command,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--disable-slash-commands",
            "--json-schema",
            json.dumps(output_schema),
        ]
        if thread_id is not None:
            argv.extend(["--conversation", thread_id])
        if execution.model:
            argv.extend(["--model", execution.model])
        if execution.reasoning:
            argv.extend(["--effort", execution.reasoning])
        message = {"event": "user", "message": {"content": prompt}}
        conversation_id = turn_id = result = None

        async def received(event: dict) -> None:
            nonlocal conversation_id, turn_id, result
            if event.get("event") == "init":
                conversation_id = str(UUID(event["conversation_id"]))
                if thread_id is not None and conversation_id != thread_id:
                    raise RuntimeError("agy resumed a different conversation")
                if on_started:
                    await on_started(conversation_id, None)
            elif event.get("event") == "step_update":
                step = event["step_update"]
                if conversation_id is None or step["conversation_id"] != conversation_id:
                    raise RuntimeError("agy step belongs to a different conversation")
                # Schema retries add native turns. Bind each to the same task.
                if step["step_type"] == "user_input":
                    index = step.get("step_index")
                    if type(index) is not int or index < 0:
                        raise RuntimeError("agy reported an invalid user input step")
                    if on_started and turn_id != str(index):
                        await on_started(conversation_id, str(index))
                    turn_id = str(index)
            elif event.get("event") == "result":
                result = event["result"]

        returncode, stderr = await self._runner.run(
            argv,
            cwd=cwd,
            env=self.env,
            timeout=execution.turn_timeout_seconds,
            input_text=json.dumps(message, ensure_ascii=False) + "\n",
            received=received,
        )
        if not isinstance(result, dict):
            raise RuntimeError(stderr or f"agy exited {returncode} without a result")
        if returncode or result.get("status") != "SUCCESS":
            reason = result.get("error") or stderr or result.get("status")
            raise RuntimeError(f"agy run failed (exit {returncode}): {redact(reason)}")
        if conversation_id is None or result.get("conversation_id") != conversation_id:
            raise RuntimeError("agy result belongs to an unknown or different conversation")
        if turn_id is None:
            raise RuntimeError("agy success result is missing its user input step")
        if result.get("structured_output") is None:
            raise RuntimeError("agy success result is missing its structured output")
        final_message = json.dumps(result["structured_output"], ensure_ascii=False)
        return RunResult(thread_id=conversation_id, turn_id=turn_id, final_message=final_message)

    async def archive(self, thread_id: str) -> None:
        # agy has no archive operation. Preserve the conversation for history and follow-ups.
        pass

    async def close(self) -> None:
        await self._runner.close()


class AgyClient:
    """Sequential ACP requests on one stdio connection owned by a task."""

    def __init__(self, writer: asyncio.StreamWriter, events: AsyncIterator[dict]):
        self.writer = writer
        self.events = events
        self.request_id = 0
        self.message_id = None
        self.chunks: list[str] = []
        self.permission_denied = False

    async def send(self, **message: Any) -> None:
        data = json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False)
        self.writer.write((data + "\n").encode())
        await self.writer.drain()

    async def request(self, method: str, **params: Any) -> dict:
        self.request_id += 1
        await self.send(id=self.request_id, method=method, params=params)
        async for message in self.events:
            if "method" in message:
                if "id" in message:
                    await self.reply(message)
                elif method == "session/prompt" and message["method"] == "session/update":
                    self.update(params["sessionId"], message["params"])
            elif message.get("id") == self.request_id:
                if "error" in message:
                    raise RuntimeError(f"agy {method} failed: {redact(message['error']['message'])}")
                return message["result"]
        raise RuntimeError(f"agy acp closed before answering {method}")

    async def reply(self, message: dict) -> None:
        # Native allow/deny rules run first. No operator is present to approve a prompt.
        if message["method"] == "session/request_permission":
            self.permission_denied = True
            self.chunks.clear()  # Progress before the denial is not a final answer.
            options = message["params"].get("options", [])
            reject = next((o for o in options if o["kind"] == "reject_once"), None)
            outcome = {"outcome": "selected", "optionId": reject["optionId"]} if reject else {"outcome": "cancelled"}
            await self.send(id=message["id"], result={"outcome": outcome})
        else:
            await self.send(id=message["id"], error={"code": -32601, "message": "Method not supported"})

    def update(self, session_id: str, params: dict) -> None:
        if params["sessionId"] != session_id:
            raise RuntimeError("agy update belongs to a different conversation")
        update = params["update"]
        if update["sessionUpdate"] == "agent_message_chunk" and update["content"]["type"] == "text":
            if self.message_id != update.get("messageId"):
                self.message_id = update.get("messageId")
                self.chunks.clear()
            self.chunks.append(update["content"]["text"])

    async def prompt(self, session_id: str, text: str) -> str | None:
        self.permission_denied = False
        self.chunks.clear()
        try:
            result = await self.request("session/prompt", sessionId=session_id, prompt=[{"type": "text", "text": text}])
        except asyncio.CancelledError:
            with contextlib.suppress(BrokenPipeError, ConnectionResetError, TimeoutError):
                async with asyncio.timeout(1):
                    await self.send(method="session/cancel", params={"sessionId": session_id})
            raise
        if result.get("stopReason") != "end_turn":
            raise RuntimeError(f"agy prompt stopped: {redact(result.get('stopReason'))}")
        answer = "".join(self.chunks)
        if not answer.strip():
            if self.permission_denied:
                return None
            raise RuntimeError("agy ended the turn without an assistant message")
        return answer
