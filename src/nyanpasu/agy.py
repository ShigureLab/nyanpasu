from __future__ import annotations

import asyncio
import contextlib
import json
import tempfile
from pathlib import Path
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

    from nyanpasu.config import NyanpasuConfig
    from nyanpasu.targets import ExecutionTarget

TURN_PREFIX = "<!-- nyanpasu-turn "
AFTER_PERMISSION_DENIAL = (
    "The last tool request was denied. Do not retry it, bypass the denial or repeat completed actions. "
    "Continue independent work under the original instructions. If a required step is blocked, "
    "do not publish or claim success. Explain what remains unverified. Only if the task is complete, "
    "put COMPLETE on a line by itself before your final answer."
)


@contextlib.contextmanager
def session_agent(instructions: str, *, structured: bool = False):
    """The CLI saves the selected agent in the session. Keep its source outside the project."""
    if not instructions:
        yield []
        return
    with tempfile.TemporaryDirectory(prefix="nyanpasu-agent-") as folder:
        # Treat file references in recalled evidence as literal text.
        body = instructions.replace("@[", "@\u200b[")
        if structured:
            # In CLI 1.6.4 a custom agent suppresses the schema finish tool.
            # One-shot memory jobs can use an always-on rule instead.
            rule = Path(folder) / ".agents/rules/nyanpasu.md"
            rule.parent.mkdir(parents=True)
            rule.write_text(f"---\ntrigger: always_on\n---\n{body}", encoding="utf-8")
            yield ["--add-dir", folder]
            return
        name = f"nyanpasu-{uuid4().hex}"
        agent = Path(folder) / ".agents/agents" / name / "agent.md"
        agent.parent.mkdir(parents=True)
        # Custom agents default to a read-only tool set without run_command.
        agent.write_text(
            f"---\nname: {name}\ndescription: Nyanpasu task agent\n"
            "tools: [read_file, edit_file, write_file, run_command, manage_task, search_web]\n"
            f"---\n{body}",
            encoding="utf-8",
        )
        yield ["--add-dir", folder, "--agent", name]


class AgyBackend:
    """One Antigravity CLI process per turn, resumed by native conversation ID."""

    def __init__(self, config: NyanpasuConfig, name: str = "agy", *, control_file: Path | None = None):
        configured = config.backends[name]
        if not isinstance(configured, AgyBackendConfig):
            raise ValueError(f"backend {name} is not an Antigravity CLI backend")
        self.config = configured
        self.env = MappingProxyType(
            process_env(configured.process, cwd=config.state_dir, backend="agy", control_file=control_file)
        )
        self._runner = JsonProcessRunner()
        self._turns: dict[tuple[str, str], AgyClient] = {}

    async def steer_turn(self, thread_id: str, turn_id: str, message: str) -> bool:
        client = self._turns.get((thread_id, turn_id))
        if client is None:
            return False
        return await client.steer(thread_id, turn_id, message)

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
            developer_instructions = ""
        if output_schema is not None:
            return await self._structured_turn(
                cwd=cwd,
                prompt=prompt,
                thread_id=thread_id,
                execution=execution,
                on_started=on_started,
                output_schema=output_schema,
                instructions=developer_instructions,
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
                key = (session_id, turn_id)
                if not index:
                    self._turns[key] = client
                try:
                    if on_started:
                        await on_started(session_id, turn_id)
                    answer = await client.prompt(session_id, f"{TURN_PREFIX}{turn_id} -->\n{text}")
                finally:
                    self._turns.pop(key, None)
                if answer is None:
                    continue
                if index:
                    status, _, answer = answer.strip().partition("\n")
                    if status.strip() != "COMPLETE" or not answer.strip():
                        break
                result = RunResult(thread_id=session_id, turn_id=turn_id, final_message=answer)
                return
            raise PermissionError("agy tool permission denied; task completion unconfirmed, see the session transcript")

        with session_agent(developer_instructions) as flags:
            returncode, stderr = await self._runner.interact(
                [*self.config.process.command, "acp", *flags],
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
        instructions: str,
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

        with session_agent(instructions, structured=True) as flags:
            returncode, stderr = await self._runner.run(
                [*argv, *flags],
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
    """One reader owns the ACP stream, including overlapping session/prompt requests."""

    def __init__(self, writer: asyncio.StreamWriter, events: AsyncIterator[dict]):
        self.writer = writer
        self.events = events
        self.request_id = 0
        self.message_id = None
        self.chunks: list[str] = []
        self.permission_denied = False
        self.initial_notices: list[str] | None = []
        self.pending_steer: asyncio.Future[bool] | None = None

    async def send(self, **message: Any) -> None:
        data = json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False)
        self.writer.write((data + "\n").encode())
        await self.writer.drain()

    async def request(self, method: str, **params: Any) -> dict:
        self.request_id += 1
        current = self.request_id
        await self.send(id=current, method=method, params=params)
        async for message in self.events:
            if "method" in message:
                if "id" in message:
                    await self.reply(message)
                elif method == "session/prompt" and message["method"] == "session/update":
                    self.update(params["sessionId"], message["params"])
            elif message.get("id") == current:
                if "error" in message:
                    raise RuntimeError(f"agy {method} failed: {redact(message['error']['message'])}")
                # agy releases the previous RPC with end_turn when the new input takes over.
                # Replies for both inputs still arrive on this stream.
                if self.pending_steer and message["result"].get("stopReason") == "end_turn":
                    current = self.request_id
                    self.chunks.clear()
                    self._finish_steer(True)
                    continue
                return message["result"]
            elif self.pending_steer and message.get("id") == self.request_id:
                self._finish_steer(False)
        raise RuntimeError(f"agy acp closed before answering {method}")

    def _finish_steer(self, accepted: bool) -> None:
        if self.pending_steer and not self.pending_steer.done():
            self.pending_steer.set_result(accepted)
        self.pending_steer = None

    async def steer(self, session_id: str, turn_id: str, message: str) -> bool:
        if self.initial_notices is not None:
            # on_started can already have notices that arrived during preparation.
            self.initial_notices.append(message)
            return True
        if self.pending_steer or self.permission_denied:
            return False
        self.request_id += 1
        ack = self.pending_steer = asyncio.get_running_loop().create_future()
        try:
            # Submission is serialized; a stalled ACP peer must not block other PRs.
            async with asyncio.timeout(5):
                await self.send(
                    id=self.request_id,
                    method="session/prompt",
                    params={
                        "sessionId": session_id,
                        "prompt": [{"type": "text", "text": f"{TURN_PREFIX}{turn_id} -->\n{message}"}],
                    },
                )
                return await ack
        except (OSError, asyncio.CancelledError):
            self._finish_steer(False)
            raise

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
        if self.initial_notices:
            text = "\n\n".join((text, *self.initial_notices))
        self.initial_notices = None
        self.permission_denied = False
        self.chunks.clear()
        try:
            result = await self.request("session/prompt", sessionId=session_id, prompt=[{"type": "text", "text": text}])
        except asyncio.CancelledError:
            with contextlib.suppress(BrokenPipeError, ConnectionResetError, TimeoutError):
                async with asyncio.timeout(1):
                    await self.send(method="session/cancel", params={"sessionId": session_id})
            raise
        finally:
            self._finish_steer(False)
        if result.get("stopReason") != "end_turn":
            raise RuntimeError(f"agy prompt stopped: {redact(result.get('stopReason'))}")
        answer = "".join(self.chunks)
        if not answer.strip():
            if self.permission_denied:
                return None
            raise RuntimeError("agy ended the turn without an assistant message")
        return answer
