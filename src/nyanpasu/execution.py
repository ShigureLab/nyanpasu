from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any, Protocol

import psutil

from nyanpasu.diagnostics import Diagnostic, diagnostic
from nyanpasu.redaction import redact

if TYPE_CHECKING:
    from pathlib import Path

    from nyanpasu.models import RunResult
    from nyanpasu.targets import ExecutionTarget

ExecutionStarted = Callable[[str, str | None], Awaitable[None]]
JsonExchange = Callable[[asyncio.StreamWriter, AsyncIterator[dict[str, Any]]], Awaitable[None]]


class ExecutionBackend(Protocol):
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
    ) -> RunResult: ...

    async def archive(self, thread_id: str) -> None: ...

    async def close(self) -> None: ...

    def runtime_info(self) -> dict: ...


class JsonProcessRunner:
    def __init__(self):
        self.diagnostics: deque[Diagnostic] = deque(maxlen=100)
        self._runs: set[asyncio.Task] = set()
        self._processes: set[asyncio.subprocess.Process] = set()

    def runtime_info(self) -> dict:
        return {
            "connection": "running" if self._runs else "idle",
            "diagnostics": list(self.diagnostics),
            "pids": sorted(proc.pid for proc in self._processes if proc.returncode is None),
        }

    async def run(
        self,
        argv: list[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        input_text: str,
        timeout: float,
        received: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> tuple[int, str]:
        async def exchange(writer: asyncio.StreamWriter, events: AsyncIterator[dict]) -> None:
            # close() flushes the queued input while we consume the CLI's output.
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                writer.write(input_text.encode("utf-8"))
            writer.close()
            async for event in events:
                await received(event)

        return await self.interact(argv, cwd=cwd, env=env, timeout=timeout, exchange=exchange)

    async def interact(
        self,
        argv: list[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        timeout: float,
        exchange: JsonExchange,
    ) -> tuple[int, str]:
        proc: asyncio.subprocess.Process | None = None

        def started(process: asyncio.subprocess.Process) -> None:
            nonlocal proc
            proc = process
            self._processes.add(process)

        task = asyncio.create_task(
            run_json_process(
                argv,
                cwd=cwd,
                env=env,
                timeout=timeout,
                exchange=exchange,
                diagnostic=lambda text: self.diagnostics.append(diagnostic(text[-8192:])),
                started=started,
            )
        )
        self._runs.add(task)
        try:
            return await task
        finally:
            self._runs.discard(task)
            if proc is not None:
                self._processes.discard(proc)

    async def close(self) -> None:
        runs = tuple(self._runs)
        for task in runs:
            task.cancel()
        results = await asyncio.gather(*runs, return_exceptions=True)
        if errors := [result for result in results if isinstance(result, Exception)]:
            raise ExceptionGroup("Failed to stop backend processes", errors)


async def _wait_for_descendants(processes: list[psutil.Process]) -> None:
    pending = processes
    while pending:
        running = []
        for process in pending:
            with contextlib.suppress(psutil.NoSuchProcess):
                if process.is_running() and process.status() not in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}:
                    running.append(process)
        pending = running
        if pending:
            # Do not use psutil.wait_procs: asyncio owns the subprocess reaper.
            await asyncio.sleep(0.05)


async def stop_process(proc: asyncio.subprocess.Process) -> None:
    """Allow the CLI to close its tools and journal before forcing a shutdown."""
    descendants = []
    with contextlib.suppress(psutil.NoSuchProcess):
        # Tools may start their own sessions. Capture ownership before the CLI
        # exits and reparents them; psutil also guards signals against PID reuse.
        descendants = psutil.Process(proc.pid).children(recursive=True)
    if os.name == "posix":
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
    elif proc.returncode is None:
        proc.terminate()
    try:
        for process in descendants:
            with contextlib.suppress(psutil.NoSuchProcess):
                process.terminate()
        await asyncio.wait_for(proc.wait(), 5)
    except TimeoutError:
        if os.name != "posix":
            proc.kill()
    finally:
        # A wrapper can exit while its children still own the output pipes.
        if os.name == "posix":
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
        for process in descendants:
            with contextlib.suppress(psutil.NoSuchProcess):
                process.kill()
        await asyncio.wait_for(proc.wait(), 5)
        await asyncio.wait_for(_wait_for_descendants(descendants), 5)


async def run_json_process(
    argv: list[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout: float,
    exchange: JsonExchange,
    diagnostic: Callable[[str], None],
    started: Callable[[asyncio.subprocess.Process], None] | None = None,
) -> tuple[int, str]:
    """Run JSONL output with stderr redacted before diagnostics or tail truncation."""
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=cwd,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=os.name == "posix",
    )
    stderr_tail = ""

    async def read_stdout():
        assert proc.stdout is not None
        async for event in json_lines(proc.stdout):
            if event.get("type", "").startswith("nyanpasu."):
                diagnostic(str(redact(event)))
            yield event

    async def read_stderr() -> None:
        assert proc.stderr is not None
        maximum = 64 * 1024

        def emit(raw: bytes) -> None:
            nonlocal stderr_tail
            value = (
                redact(raw.decode("utf-8", "replace"))
                if len(raw) <= maximum
                else "stderr line exceeded 64 KiB; content omitted."
            )
            stderr_tail = (stderr_tail + value + "\n")[-8192:]
            diagnostic(value)

        pending = b""
        oversized = False
        while chunk := await proc.stderr.read(maximum):
            *lines, pending = (pending + chunk).split(b"\n")
            for line in lines:
                if not oversized:
                    emit(line)
                oversized = False
            if len(pending) > maximum:
                if not oversized:
                    emit(pending)
                pending = b""
                oversized = True
        if pending and not oversized:
            emit(pending)

    async def communicate() -> None:
        assert proc.stdin is not None
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(read_stderr())
            events = read_stdout()
            await exchange(proc.stdin, events)
            proc.stdin.close()
            # An interactive peer can still emit notifications while shutting down.
            async for _ in events:
                pass
            await proc.wait()

    try:
        if started is not None:
            started(proc)
        try:
            await asyncio.wait_for(communicate(), timeout)
        except ExceptionGroup as error:
            if len(error.exceptions) == 1:
                raise error.exceptions[0] from None
            raise
        assert proc.returncode is not None
        return proc.returncode, stderr_tail.strip()
    finally:
        await stop_process(proc)


async def json_lines(stream: asyncio.StreamReader):
    """Read bounded JSONL, retaining malformed/oversized lines as visible records."""
    pending = bytearray()
    oversized = False
    maximum = 16 * 1024 * 1024
    while chunk := await stream.read(65536):
        pending.extend(chunk)
        while b"\n" in pending:
            raw, _, remainder = pending.partition(b"\n")
            pending = bytearray(remainder)
            if oversized:
                yield {"type": "nyanpasu.invalid_json", "text": raw.decode("utf-8", "replace")}
                oversized = False
            elif raw.strip():
                yield parse_json_line(bytes(raw))
        if len(pending) > maximum:
            yield {
                "type": "nyanpasu.capture_gap",
                "text": "JSON line exceeded 16 MiB; raw fragments retained, semantic parsing unavailable.",
            }
            yield {"type": "nyanpasu.invalid_json", "text": pending.decode("utf-8", "replace")}
            pending.clear()
            oversized = True
    if pending:
        yield (
            parse_json_line(bytes(pending))
            if not oversized
            else {"type": "nyanpasu.invalid_json", "text": pending.decode("utf-8", "replace")}
        )


def parse_json_line(raw: bytes) -> dict[str, Any]:
    try:
        value = json.loads(raw.decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("Expected a JSON object")
        return value
    except (ValueError, UnicodeDecodeError) as exc:
        return {"type": "nyanpasu.invalid_json", "text": raw.decode("utf-8", "replace"), "error": str(exc)}
