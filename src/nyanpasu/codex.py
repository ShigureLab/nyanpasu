from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Protocol

from nyanpasu.config import CodexBackendConfig
from nyanpasu.diagnostics import diagnostic
from nyanpasu.environment import codex_home, process_env
from nyanpasu.execution import ExecutionStarted, json_lines, stop_process
from nyanpasu.models import RunResult
from nyanpasu.transcript.codex import open_rollout

if TYPE_CHECKING:
    from nyanpasu.config import NyanpasuConfig
    from nyanpasu.diagnostics import Diagnostic
    from nyanpasu.targets import ExecutionTarget

SUBPROCESS_BUFFER_LIMIT = 64 * 1024 * 1024
TASK_CONTEXT_PREFIX = "Nyanpasu task context "


@dataclass(frozen=True)
class CodexTaskContext:
    context_key: str
    instructions: str
    memory: str = ""
    control: str = ""


class CodexTurnError(RuntimeError):
    def __init__(self, status: str | None, error: dict[str, Any] | None) -> None:
        super().__init__(f"codex turn ended with status {status}: {error}")
        self.code = error.get("codexErrorInfo") if error else None


class CodexRequestError(RuntimeError):
    def __init__(self, error: dict[str, Any]) -> None:
        super().__init__(str(error))
        self.code = error.get("code")
        self.message = error.get("message")


class EmptyThreadMissingRollout(RuntimeError):
    """Codex has metadata for an unloaded, empty thread but no rollout to archive."""


class CodexSessionSource(Protocol):
    async def read_thread(self, thread_id: str) -> dict[str, Any]: ...

    async def list_turns(self, thread_id: str, cursor: str | None = None) -> dict[str, Any]: ...


class CodexAppServerBackend:
    def __init__(self, config: NyanpasuConfig, name: str = "codex", *, control_file: Path | None = None) -> None:
        configured = config.backends[name]
        if not isinstance(configured, CodexBackendConfig):
            raise ValueError(f"backend {name} is not a Codex backend")
        self.config = configured
        self._env = MappingProxyType(safe_codex_env(config, name, control_file=control_file))
        self.native_home = codex_home(self._env)
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._next_id = 1
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._turn_waiters: dict[tuple[str, str], asyncio.Future[dict[str, Any]]] = {}
        self._completed_turns: dict[tuple[str, str], dict[str, Any]] = {}
        self._agent_messages: dict[tuple[str, str], list[str]] = {}
        self._start_lock = asyncio.Lock()
        self._stderr_task: asyncio.Task[None] | None = None
        self.diagnostics: deque[Diagnostic] = deque(maxlen=100)

    def runtime_info(self) -> dict:
        return {
            "connection": "connected" if self._proc is not None and self._proc.returncode is None else "idle",
            "diagnostics": list(self.diagnostics),
            "pids": [self._proc.pid] if self._proc is not None and self._proc.returncode is None else [],
        }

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
        task_context: CodexTaskContext | None = None,
    ) -> RunResult:
        key: tuple[str, str] | None = None
        try:
            await self._ensure_started()
            thread_params: dict[str, Any] = {
                "cwd": str(cwd),
                "approvalPolicy": self.config.options.approval_policy,
                "approvalsReviewer": self.config.options.approvals_reviewer,
                "sandbox": self.config.options.sandbox,
                "model": execution.model,
            }
            if thread_id:
                thread_params["threadId"] = thread_id
                # Returning the entire history can exceed the JSONL frame limit.
                thread_params["excludeTurns"] = True
            if execution.reasoning:
                thread_params["config"] = {"model_reasoning_effort": execution.reasoning}
            thread = (await self._request("thread/resume" if thread_id else "thread/start", thread_params))["thread"]
            active_thread_id = str(thread["id"])
            await self._request("thread/memoryMode/set", {"threadId": active_thread_id, "mode": "disabled"})
            if on_started:
                await on_started(active_thread_id, None)
            items = []
            if task_context is not None:
                task_digest = hashlib.sha256(task_context.context_key.encode()).hexdigest()
                task_prefix = f"{TASK_CONTEXT_PREFIX}{task_digest} "
                sections = {"instructions": f"{task_prefix}instructions\n\n{task_context.instructions}"}
                if task_context.control:
                    sections["control"] = f"{task_prefix}control\n\n{task_context.control}"
                if task_context.memory:
                    sections["memory"] = f"{task_prefix}memory\n\n{task_context.memory}"
                path = thread.get("path") if thread_id else None
                retained = (
                    await asyncio.to_thread(_retained_task_context, self.native_home, Path(path), task_prefix, sections)
                    if path
                    else set()
                )
                items.extend(_developer_message(text) for section, text in sections.items() if section not in retained)
            if developer_instructions:
                items.append(_developer_message(developer_instructions))
            if items:
                # Inject only sections absent from the restored history. additionalContext truncates long blocks.
                await self._request(
                    "thread/inject_items",
                    {"threadId": active_thread_id, "items": items},
                )
            start = asyncio.create_task(
                self._request(
                    "turn/start",
                    {
                        "threadId": active_thread_id,
                        "input": [{"type": "text", "text": prompt, "text_elements": []}],
                        "cwd": str(cwd),
                        "approvalPolicy": self.config.options.approval_policy,
                        "approvalsReviewer": self.config.options.approvals_reviewer,
                        "sandboxPolicy": self._sandbox_policy(cwd),
                        "model": execution.model,
                        "effort": execution.reasoning,
                        **({"outputSchema": output_schema} if output_schema is not None else {}),
                    },
                )
            )
            try:
                turn = await asyncio.shield(start)
            except asyncio.CancelledError:
                turn = await start
                await self._interrupt_turn((active_thread_id, str(turn["turn"]["id"])))
                raise
            turn_id = str(turn["turn"]["id"])
            key = (active_thread_id, turn_id)
            if on_started:
                await on_started(active_thread_id, turn_id)
            completed = self._completed_turns.pop(key, None)
            if completed is None:
                waiter = asyncio.get_running_loop().create_future()
                self._turn_waiters[key] = waiter
                try:
                    completed = await asyncio.wait_for(asyncio.shield(waiter), timeout=execution.turn_timeout_seconds)
                except (asyncio.CancelledError, TimeoutError) as exc:
                    await self._interrupt_turn(key)
                    key = None
                    if isinstance(exc, TimeoutError):
                        raise TimeoutError(f"Codex turn timed out after {execution.turn_timeout_seconds}s") from exc
                    raise
                finally:
                    self._turn_waiters.pop((active_thread_id, turn_id), None)
            final_message = self._last_agent_message(completed.get("turn", {}).get("items", []))
            messages = self._agent_messages.pop(key, [])
            if not final_message:
                final_message = "\n".join(messages)
            status = completed.get("turn", {}).get("status")
            if status != "completed":
                error = completed.get("turn", {}).get("error")
                raise CodexTurnError(status, error)
            return RunResult(
                thread_id=active_thread_id,
                turn_id=turn_id,
                final_message=final_message.strip(),
            )
        except asyncio.CancelledError:
            if key is not None:
                await self._interrupt_turn(key)
            raise
        finally:
            if key is not None:
                self._turn_waiters.pop(key, None)
                self._agent_messages.pop(key, None)

    async def steer_turn(self, thread_id: str, turn_id: str, message: str) -> bool:
        result = await self._request_started(
            "turn/steer",
            {
                "threadId": thread_id,
                "expectedTurnId": turn_id,
                "input": [{"type": "text", "text": message, "text_elements": []}],
            },
        )
        return result["turnId"] == turn_id

    async def _interrupt_turn(self, key: tuple[str, str]) -> None:
        # The RPC acknowledgement is not execution completion. Keep the workspace
        # until the server has emitted turn/completed as well.
        if self._completed_turns.pop(key, None) is not None:
            return
        waiter = self._turn_waiters.setdefault(key, asyncio.get_running_loop().create_future())
        try:
            if not waiter.done():
                await self._request("turn/interrupt", {"threadId": key[0], "turnId": key[1]})
            await asyncio.wait_for(asyncio.shield(waiter), timeout=30)
        except Exception as exc:
            raise RuntimeError("Cannot confirm Codex stopped; preserve its workspace") from exc
        finally:
            self._turn_waiters.pop(key, None)
            self._agent_messages.pop(key, None)

    async def read_thread(self, thread_id: str) -> dict[str, Any]:
        result = await self._request("thread/read", {"threadId": thread_id, "includeTurns": False})
        return result["thread"]

    async def list_turns(self, thread_id: str, cursor: str | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {
            "threadId": thread_id,
            "itemsView": "full",
            "sortDirection": "asc",
            "limit": 50,
        }
        if cursor is not None:
            params["cursor"] = cursor
        return await self._request("thread/turns/list", params)

    async def _ensure_started(self) -> None:
        async with self._start_lock:
            if self._proc is not None and self._proc.returncode is None:
                return
            await self._reset_dead_process()
            argv = [
                *self.config.process.command,
                "-c",
                "features.memories=false",
                "app-server",
                "--listen",
                "stdio://",
            ]
            self._proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=self._env,
                limit=SUBPROCESS_BUFFER_LIMIT,
                start_new_session=os.name == "posix",
            )
            self._reader_task = asyncio.create_task(self._read_loop())
            self._stderr_task = asyncio.create_task(self._drain_stderr())
            await self._request_started(
                "initialize",
                {
                    "clientInfo": {"name": "nyanpasu", "title": "Nyanpasu", "version": "0.1.0"},
                    "capabilities": {"experimentalApi": True, "requestAttestation": False},
                },
            )
            await self._write({"method": "initialized"})

    async def _request(self, method: str, params: dict[str, Any] | None) -> dict[str, Any]:
        await self._ensure_started()
        return await self._request_started(method, params)

    async def _request_started(self, method: str, params: dict[str, Any] | None) -> dict[str, Any]:
        request_id = self._next_id
        self._next_id += 1
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        request = {"id": request_id, "method": method, "params": params}
        timeout = self.config.options.rpc_timeout_seconds
        try:
            await self._write(request)
            return await asyncio.wait_for(future, timeout)
        except TimeoutError as exc:
            raise TimeoutError(f"Codex RPC {method} timed out after {timeout}s") from exc
        finally:
            self._pending.pop(request_id, None)

    async def _reset_dead_process(self) -> None:
        if self._proc is None:
            return
        if self._proc.returncode is None:
            return
        self._fail_pending(RuntimeError(f"codex app-server exited with {self._proc.returncode}"))
        await stop_process(self._proc)
        if self._reader_task is not None:
            self._reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reader_task
        self._proc = None
        self._reader_task = None
        self._pending.clear()
        self._turn_waiters.clear()
        self._completed_turns.clear()
        self._agent_messages.clear()
        if self._stderr_task is not None:
            self._stderr_task.cancel()

    async def _write(self, message: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise RuntimeError("codex app-server is not running")
        self._proc.stdin.write((json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8"))
        await self._proc.stdin.drain()

    async def _respond(self, request_id: int, result: dict[str, Any]) -> None:
        await self._write({"id": request_id, "result": result})

    async def _drain_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        async for line in self._proc.stderr:
            self.diagnostics.append(diagnostic(line.decode("utf-8", "replace")))

    async def _read_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            async for message in json_lines(self._proc.stdout):
                self._handle_message(message)
            self._fail_pending(RuntimeError("codex app-server closed its output stream"))
        except (OSError, ValueError) as exc:
            self._fail_pending(exc)

    def _handle_message(self, message: dict[str, Any]) -> None:
        if "id" in message and ("result" in message or "error" in message):
            request_id = int(message["id"])
            future = self._pending.pop(request_id, None)
            if future is not None and not future.done():
                if "error" in message:
                    future.set_exception(CodexRequestError(message["error"]))
                else:
                    future.set_result(message.get("result", {}))
            return

        method = message.get("method")
        if method == "turn/completed":
            self._handle_turn_completed(message.get("params", {}))
        elif method == "item/completed":
            self._handle_item_completed(message.get("params", {}))
        elif message.get("type") == "event_msg":
            self._handle_event_payload(message.get("payload", {}))
        elif "id" in message:
            self._handle_server_request(message)

    def _handle_server_request(self, message: dict[str, Any]) -> None:
        try:
            request_id = int(message["id"])
        except (TypeError, ValueError):
            return
        method = str(message.get("method") or "")
        if method in {"execCommandApproval", "applyPatchApproval"}:
            self._schedule_response(request_id, {"decision": "denied"})
        elif method == "item/commandExecution/requestApproval":
            self._schedule_response(request_id, {"decision": "decline"})
        elif method == "item/fileChange/requestApproval":
            self._schedule_response(request_id, {"decision": "decline"})
        elif method == "item/tool/requestUserInput":
            self._schedule_response(request_id, {"answers": {}})
        elif method == "item/tool/call":
            self._schedule_response(
                request_id,
                {
                    "success": False,
                    "contentItems": [{"type": "inputText", "text": "Dynamic tools are not available in Nyanpasu."}],
                },
            )
        elif method == "item/permissions/requestApproval":
            self._schedule_response(
                request_id,
                {
                    "permissions": {
                        "network": {"enabled": False},
                        "fileSystem": {"read": [], "write": []},
                    },
                    "scope": "turn",
                    "strictAutoReview": True,
                },
            )
        else:
            self._schedule_error(request_id, -32601, f"unsupported app-server request: {method}")

    def _schedule_response(self, request_id: int, result: dict[str, Any]) -> None:
        asyncio.create_task(self._respond(request_id, result))

    def _schedule_error(self, request_id: int, code: int, message: str) -> None:
        asyncio.create_task(self._write({"id": request_id, "error": {"code": code, "message": message}}))

    def _handle_turn_completed(self, params: Any) -> None:
        if not isinstance(params, dict):
            return
        thread_id = str(params.get("threadId"))
        turn_id = str(params.get("turn", {}).get("id"))
        if not thread_id or not turn_id:
            return
        self._complete_turn((thread_id, turn_id), params)

    def _handle_item_completed(self, params: Any) -> None:
        if not isinstance(params, dict):
            return
        item = params.get("item", {})
        if isinstance(item, dict) and item.get("type") == "agentMessage":
            thread_id = str(params.get("threadId"))
            turn_id = str(params.get("turnId"))
            self._agent_messages.setdefault((thread_id, turn_id), []).append(str(item.get("text", "")))

    def _handle_event_payload(self, payload: Any) -> None:
        if not isinstance(payload, dict):
            return
        payload_type = payload.get("type")
        if payload_type == "agent_message" and payload.get("phase") == "final_answer":
            thread_id = str(payload.get("thread_id") or payload.get("threadId") or "")
            turn_id = str(payload.get("turn_id") or payload.get("turnId") or "")
            if thread_id and turn_id:
                self._agent_messages.setdefault((thread_id, turn_id), []).append(str(payload.get("message", "")))
        elif payload_type == "task_complete":
            turn_id = str(payload.get("turn_id") or payload.get("turnId") or "")
            if not turn_id:
                return
            explicit_thread = payload.get("thread_id") or payload.get("threadId")
            candidates = (
                [explicit_thread] if explicit_thread else [key[0] for key in self._turn_waiters if key[1] == turn_id]
            )
            if len(candidates) != 1:
                return
            for thread_id in candidates:
                key = (thread_id, turn_id)
                self._complete_turn(
                    key,
                    {
                        "threadId": thread_id,
                        "turn": {
                            "id": turn_id,
                            "status": "completed",
                            "items": [{"type": "agentMessage", "text": payload.get("last_agent_message", "")}],
                        },
                    },
                )

    def _complete_turn(self, key: tuple[str, str], params: dict[str, Any]) -> None:
        future = self._turn_waiters.get(key)
        if future is not None and not future.done():
            future.set_result(params)
        else:
            self._completed_turns[key] = params

    def _fail_pending(self, exc: Exception) -> None:
        for pending in (self._pending, self._turn_waiters):
            for future in list(pending.values()):
                if not future.done():
                    future.set_exception(exc)
            pending.clear()

    def _last_agent_message(self, items: list[dict[str, Any]]) -> str:
        for item in reversed(items):
            if item.get("type") == "agentMessage":
                return str(item.get("text", ""))
        return ""

    def _sandbox_policy(self, cwd: Path) -> dict[str, Any]:
        if self.config.options.sandbox == "workspace-write":
            return {
                "type": "workspaceWrite",
                "writableRoots": [str(cwd)],
                "networkAccess": True,
                "excludeTmpdirEnvVar": False,
                "excludeSlashTmp": False,
            }
        if self.config.options.sandbox == "read-only":
            return {"type": "readOnly", "networkAccess": True}
        return {"type": "dangerFullAccess"}

    async def archive(self, thread_id: str) -> None:
        await self._ensure_started()
        try:
            await self._request("thread/archive", {"threadId": thread_id})
        except RuntimeError as exc:
            thread = await self.read_thread(thread_id)
            path = thread.get("path")
            if path and Path(path).parent.name == "archived_sessions":
                return
            if (
                isinstance(exc, CodexRequestError)
                and exc.code == -32600
                and exc.message == f"no rollout found for thread id {thread_id}"
                and thread.get("preview") == ""
                and thread.get("status", {}).get("type") == "notLoaded"
            ):
                raise EmptyThreadMissingRollout(str(exc)) from exc
            raise

    async def ensure_unarchived(self, thread_id: str) -> None:
        thread = await self.read_thread(thread_id)
        if (path := thread.get("path")) and Path(path).parent.name == "archived_sessions":
            await self._request("thread/unarchive", {"threadId": thread_id})

    async def close(self) -> None:
        if self._proc is None:
            return
        await stop_process(self._proc)
        if self._reader_task is not None:
            self._reader_task.cancel()
        if self._stderr_task is not None:
            self._stderr_task.cancel()
        self._fail_pending(RuntimeError("codex app-server closed"))


def _developer_message(text: str) -> dict[str, Any]:
    return {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": text}]}


def _retained_task_context(root: Path, path: Path, task_prefix: str, sections: dict[str, str]) -> set[str]:
    # A long tool result may put still-active instructions far behind the tail.
    # Stream the journal and keep only the latest version of each section.
    retained: set[str] = set()

    def observe(item: dict) -> None:
        if item.get("role") != "developer":
            return
        for part in item.get("content", []):
            text = part.get("text", "")
            if not text.startswith(TASK_CONTEXT_PREFIX):
                continue
            if not text.startswith(task_prefix):
                retained.clear()
                continue
            section = text.partition("\n")[0].removeprefix(task_prefix)
            if sections.get(section) == text:
                retained.add(section)
            else:
                retained.discard(section)

    marker = TASK_CONTEXT_PREFIX.encode()
    try:
        with open_rollout(path, root) as rollout:
            for line in rollout:
                if marker not in line and b'"compacted"' not in line and b'"thread_rolled_back"' not in line:
                    continue
                entry = json.loads(line)
                kind, payload = entry["type"], entry["payload"]
                if kind == "compacted":
                    retained.clear()
                    for item in payload.get("replacement_history") or ():
                        observe(item)
                elif kind == "event_msg" and payload.get("type") == "thread_rolled_back":
                    retained.clear()
                elif kind == "response_item":
                    observe(payload)
    except (OSError, ValueError):
        return set()
    return retained


def safe_codex_env(config: NyanpasuConfig, name: str = "codex", *, control_file: Path | None = None) -> dict[str, str]:
    return process_env(config.backends[name].process, cwd=config.state_dir, backend="codex", control_file=control_file)
