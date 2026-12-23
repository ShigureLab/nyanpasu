from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import json
import os
import random
import time
import traceback
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from importlib.metadata import entry_points
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import anyio.to_thread as to_thread
from loguru import logger
from nyanpasu_memory.consolidation import (
    MEMORY_TASK_KINDS,
    MemoryPolicy,
)
from nyanpasu_memory.store import (
    MemoryAccess,
    MemoryDenied,
    MemoryService,
)

from nyanpasu.agy import AgyBackend
from nyanpasu.backends import Backends
from nyanpasu.codex import CodexAppServerBackend, CodexTaskContext, CodexTurnError
from nyanpasu.git_ops import WorktreeManager
from nyanpasu.models import (
    AgentContext,
    AgentTask,
    SubtaskFollowup,
    SubtaskRequest,
    TaskAction,
    TaskRunResult,
    TaskRunSummary,
    TaskStatus,
)
from nyanpasu.store import StateStore, replace_context
from nyanpasu.task_control import TaskControl

if TYPE_CHECKING:
    from nyanpasu_memory.runtime import MemoryPlugin

    from nyanpasu.config import NyanpasuConfig
    from nyanpasu.control_tools import ToolSpec
    from nyanpasu.plugins import SteerPrompt, SubtaskPreparer, TaskPreparer

SteerTarget = tuple[AgentTask, Callable[[str], Awaitable[bool]]]
PostProcessHook = Callable[[AgentTask, TaskRunResult], Awaitable[None]]
CODEX_WAIT_INSTRUCTIONS = (
    "Use short tool yields when you have independent work to do. When you need a running tool's result, "
    "wait on the same cell (`functions.wait`) or shell session (`write_stdin`) with `yield_time_ms=20000`, "
    "bounded by any shorter deadline. After a still-running reply with no new output, keep using the bounded wait "
    "on that handle. For an awaited `write_stdin` poll, allow at least as much time in the enclosing `functions.exec`."
)
CAPACITY_RETRY_DELAYS = (60, 120, 240, 480, 900)


class _RetryScheduled(Exception):
    pass


class WorktreeBackend(Protocol):
    def prepare_context(self, task: AgentTask, existing: AgentContext | None) -> AgentContext: ...

    def prepare_event_snapshot(self, task: AgentTask) -> Path | None: ...

    def remove_worktree(self, workspace, path: Path | None) -> None: ...


class AgentService:
    def __init__(
        self,
        config: NyanpasuConfig,
        *,
        store: StateStore | None = None,
        worktrees: WorktreeBackend | None = None,
        backends: Backends | None = None,
    ) -> None:
        self.config = config
        self.store = store or StateStore(config.db_path)
        self.worktrees = worktrees or WorktreeManager(config)
        self.backends = backends or Backends(config)
        self.memory_plugin: MemoryPlugin = entry_points(group="nyanpasu.memory")["default"].load()(self)
        self.control = TaskControl(self)
        self._semaphore = asyncio.Semaphore(config.runtime.concurrency)
        self._subtask_limits: dict[str, asyncio.Semaphore] = {}
        self._context_locks: dict[str, asyncio.Lock] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._runners: dict[str, asyncio.Task[None]] = {}
        self._lease_heartbeats: set[asyncio.Task[None]] = set()
        self._admitted_roots: set[str] = set()
        self._submit_lock = asyncio.Lock()
        self._steerable_turns: dict[str, SteerTarget] = {}
        self._steer_prompts: dict[str, SteerPrompt] = {}
        self._post_process_hooks: dict[str, list[PostProcessHook]] = {}
        self._subtask_preparers: dict[str, SubtaskPreparer] = {}
        self._task_preparers: dict[str, TaskPreparer] = {}
        self._owner_id = f"{os.uname().nodename}:{os.getpid()}:{id(self)}"

    @property
    def memory(self) -> MemoryService:
        return self.memory_plugin.memory

    def add_memory_policy(self, plugin_id: str, task_kind: str, policy: MemoryPolicy) -> None:
        self.memory_plugin.add_memory_policy(plugin_id, task_kind, policy)

    async def sweep_memory(self) -> list[AgentTask]:
        return await self.memory_plugin.sweep_memory()

    async def rebuild_memory(self, source_task_id: str, *, fresh: bool = False) -> AgentTask:
        return await self.memory_plugin.rebuild_memory(source_task_id, fresh=fresh)

    async def rebuild_all_memory(self, *, fresh: bool = False) -> list[AgentTask]:
        return await self.memory_plugin.rebuild_all_memory(fresh=fresh)

    async def wait_for_memory(self, task_id: str) -> TaskRunSummary:
        return await self.memory_plugin.wait_for_memory(task_id)

    async def startup(self) -> None:
        await to_thread.run_sync(self.memory.validate_format)
        # A failed or interrupted cleanup remains closing and must be retried.
        closing = await to_thread.run_sync(self.store.closing_contexts)
        keys = {scope.context_key for scope in closing}
        for scope in closing:
            if scope.parent_context_key in keys:
                continue
            records = await to_thread.run_sync(self.store.tasks_for_scope, scope.context_key, scope.generation)
            if any(record.action is TaskAction.CLEANUP and record.task_id in self._runners for record in records):
                continue
            source = await to_thread.run_sync(self.store.task_request, records[0].task_id)
            try:
                await self.run_now(
                    source.model_copy(
                        update={
                            "task_id": f"cleanup:{scope.context_key}:{time.time_ns()}",
                            "action": TaskAction.CLEANUP,
                            "prompt": "",
                            "dedupe_key": None,
                            "coalesce_key": None,
                            "spawned_by_task_id": None,
                        }
                    )
                )
            except Exception:
                logger.exception("context cleanup recovery failed context={}", scope.context_key)

        async with self._submit_lock:
            for task in await to_thread.run_sync(self.store.unfinished_tasks):
                if task.spawned_by_task_id is not None:
                    continue  # Its admitted root restores the whole execution tree.
                if task.action is not TaskAction.CLEANUP and not await to_thread.run_sync(
                    self.store.task_is_active, task.task_id
                ):
                    continue
                plugin_id = task.metadata.get("plugin_id")
                if plugin_id and plugin_id not in self.config.enabled_plugin_ids:
                    logger.warning(
                        "task recovery deferred: plugin disabled task_id={} plugin={}", task.task_id, plugin_id
                    )
                    continue
                self._preparer_for(task)
                self._schedule(task)
                logger.info("task recovery scheduled task_id={} context={}", task.task_id, task.context_key)

        self.memory_plugin.start_producer()

    def _schedule(self, task: AgentTask) -> None:
        if task.task_id in self._runners:
            return
        runner = asyncio.create_task(self._run_task_guarded(task), name=task.task_id)
        self._tasks.add(runner)
        self._runners[task.task_id] = runner
        runner.add_done_callback(self._tasks.discard)
        runner.add_done_callback(self._runner_finished)

    def _runner_finished(self, runner: asyncio.Task[None]) -> None:
        error = None if runner.cancelled() else runner.exception()
        # A failed interrupt must keep blocking cleanup on this live backend.
        # Closing scopes persist the recovery work across service restarts.
        if error is None or not runner.cancelling():
            self._runners.pop(runner.get_name(), None)

    async def submit(self, task: AgentTask) -> dict[str, Any]:
        async with self._submit_lock:
            task = self._admit(task)
            logger.info(
                "task submit received task_id={} action={} context={}",
                task.task_id,
                task.action.value,
                task.context_key,
            )
            coalesce_since = time.time() - self.config.runtime.coalesce_window_seconds if task.coalesce_key else None
            active = self._steer_target(task)
            if active:
                coalesce_since = None
            self._preparer_for(task)
            is_new, active_task_id = await to_thread.run_sync(
                functools.partial(
                    self.store.enqueue_task,
                    task,
                    coalesce_since=coalesce_since,
                )
            )
            if not is_new:
                logger.info("task submit skipped duplicate task_id={} key={}", task.task_id, task.key)
                return {"accepted": False, "duplicate": True, "task_id": task.task_id}
            if task.action is TaskAction.IGNORED:
                await self._complete_ignored_task(task)
                logger.info("task submit ignored task_id={} context={}", task.task_id, task.context_key)
                return {"accepted": True, "ignored": True, "task_id": task.task_id}
            if active_task_id is not None:
                logger.info(
                    "task submit coalesced task_id={} into={} context={}",
                    task.task_id,
                    active_task_id,
                    task.context_key,
                )
                return {
                    "accepted": True,
                    "coalesced": True,
                    "task_id": task.task_id,
                    "coalesced_into": active_task_id,
                }
            if active and await self._steer((task,), active):
                return {"accepted": True, "task_id": task.task_id, "steered_into": active[0].task_id}
            if task.action is TaskAction.CLEANUP:
                task = await to_thread.run_sync(self.store.task_request, task.task_id)
                await to_thread.run_sync(self.store.begin_context_cleanup, task.context_key, task.context_generation)
            self._schedule(task)
            logger.info("task submit queued task_id={} context={}", task.task_id, task.context_key)
            return {"accepted": True, "task_id": task.task_id, "action": task.action.value}

    def _steer_target(self, task: AgentTask) -> SteerTarget | None:
        active = self._steerable_turns.get(task.context_key)
        if task.action is not TaskAction.RUN or not task.steer_key or not active:
            return None
        target, _ = active
        if (task.steer_key, task.kind, task.execution, task.memory, task.metadata.get("plugin_id")) == (
            target.steer_key,
            target.kind,
            target.execution,
            target.memory,
            target.metadata.get("plugin_id"),
        ):
            return active
        return None

    async def _start_steering(self, task: AgentTask, send: Callable[[str], Awaitable[bool]]) -> None:
        # Events can arrive during preparation or while the parent waits for children.
        # Never split a batch that also includes a new revision or a non-steerable request.
        async with self._submit_lock:
            active = (task, send)
            self._steerable_turns[task.context_key] = active
            pending = await to_thread.run_sync(self.store.queued_followup, task)
            if pending and all(self._steer_target(item) is active for item in pending):
                await self._steer(pending, active)

    async def _steer(self, tasks: tuple[AgentTask, ...], active: SteerTarget) -> bool:
        target, send = active
        render = self._steer_prompts.get(target.metadata.get("plugin_id", ""))
        try:
            message = (
                await to_thread.run_sync(render, target, tasks) if render else "\n".join(item.prompt for item in tasks)
            )
            if message and not await send(message):
                return False
        except (RuntimeError, OSError, TimeoutError) as exc:
            logger.info("Turn steer unavailable for {}: {}", target.task_id, type(exc).__name__)
            return False
        return await to_thread.run_sync(self.store.mark_task_steered, tasks[0].task_id, target.task_id, len(tasks))

    async def run_now(self, task: AgentTask) -> TaskRunResult:
        task = self._admit(task)
        logger.info(
            "task run_now received task_id={} action={} context={}",
            task.task_id,
            task.action.value,
            task.context_key,
        )
        is_new = await to_thread.run_sync(self.store.record_task, task)
        if not is_new:
            logger.info("task run_now duplicate task_id={} key={}", task.task_id, task.key)
            raise ValueError(f"duplicate task id or dedupe key: {task.key}")
        if task.action is TaskAction.IGNORED:
            return await self._complete_ignored_task(task)
        try:
            result = await self._run_task(task)
        except Exception:
            logger.exception("task run_now failed task_id={} context={}", task.task_id, task.context_key)
            raise
        if result is None:
            raise ValueError(f"task already handled by another worker: {task.key}")
        return result

    def add_post_process_hook(self, plugin_id: str, hook: PostProcessHook) -> None:
        self._post_process_hooks.setdefault(plugin_id, []).append(hook)

    def _admit(self, task: AgentTask, *, memory_job: bool = False) -> AgentTask:
        if not memory_job and (task.kind in MEMORY_TASK_KINDS or task.task_id.startswith("memory:")):
            raise MemoryDenied(
                "memory task kinds and memory: task IDs are reserved for service-created background jobs"
            )
        access = task.memory if self.config.memory.enabled else MemoryAccess()
        if any(domain != "public" for domain in access.read_domains) and self.config.server.token is None:
            raise ValueError("non-public memory requires authenticated service endpoints")
        return task.model_copy(
            update={
                "execution": self.config.resolve_execution(task.kind, task.execution_override),
                "memory": access,
            }
        )

    async def _complete_ignored_task(self, task: AgentTask) -> TaskRunResult:
        result = TaskRunResult(
            task_id=task.task_id,
            status=TaskStatus.COMPLETED,
            backend=await to_thread.run_sync(self.store.task_backend, task.task_id),
            thread_id=None,
            turn_id=None,
            final_message="",
        )
        await to_thread.run_sync(self.store.mark_task_done, result)
        return result

    def add_task_preparer(self, plugin_id: str, preparer: TaskPreparer, *, steer: SteerPrompt | None = None) -> None:
        self._task_preparers[plugin_id] = preparer
        if steer is not None:
            self._steer_prompts[plugin_id] = steer

    def add_subtask_preparer(self, plugin_id: str, preparer: SubtaskPreparer) -> None:
        self._subtask_preparers[plugin_id] = preparer

    def limit_subtask_concurrency(self, kind: str, limit: int) -> None:
        if limit < 1 or kind in self._subtask_limits:
            raise ValueError(f"subtask concurrency for {kind} must be positive and registered once")
        self._subtask_limits[kind] = asyncio.Semaphore(limit)

    def add_task_control_tools(self, plugin_id: str, tools: tuple[ToolSpec[Any], ...]) -> None:
        self.control.register(plugin_id, tools)

    async def _run_task_guarded(self, task: AgentTask) -> None:
        try:
            await self._run_task(task)
        except asyncio.CancelledError:
            logger.info("task cancelled task_id={} context={}", task.task_id, task.context_key)
            raise
        except Exception:
            logger.exception("task failed task_id={} context={}", task.task_id, task.context_key)
            raise

    async def _run_task(self, task: AgentTask) -> TaskRunResult | None:
        if task.action is TaskAction.CLEANUP:
            task = await to_thread.run_sync(self.store.task_request, task.task_id)
            try:
                await self._stop_context_tree(task)
                async with self._context_execution(task):
                    return await self._cleanup_context(task)
            except asyncio.CancelledError:
                await to_thread.run_sync(self.store.mark_task_interrupted, task.task_id, "Cleanup interrupted")
                raise
            except Exception as exc:
                await to_thread.run_sync(self.store.mark_task_failed, task.task_id, str(exc))
                raise
        if task.spawned_by_task_id is not None:
            root = await to_thread.run_sync(self.store.root_task_id, task.task_id)
            if root not in self._admitted_roots:
                raise RuntimeError("subtask has no admitted root execution")
            async with self._context_execution(task):
                try:
                    return await self._run_task_attempts(task)
                finally:
                    await self._cleanup_finished_subtask(task)
        # Waiting for a busy context must not reserve capacity needed by other contexts.
        async with self._context_execution(task):
            try:
                return await self._run_task_attempts(task)
            finally:
                await self._stop_descendants(task.task_id)
                self._admitted_roots.discard(task.task_id)

    async def _run_task_attempts(self, task: AgentTask) -> TaskRunResult | None:
        while await to_thread.run_sync(self.store.task_is_active, task.task_id):
            record = await to_thread.run_sync(self.store.task_run, task.task_id)
            if record.retry_at is not None:
                await asyncio.sleep(max(0, record.retry_at - time.time()))
            capacity = self._semaphore if task.spawned_by_task_id is None else contextlib.nullcontext()
            try:
                async with capacity:
                    if task.spawned_by_task_id is None:
                        self._admitted_roots.add(task.task_id)
                        for child in await to_thread.run_sync(self.store.subtasks, task.task_id):
                            if await to_thread.run_sync(self.store.task_is_active, child.task_id):
                                self._schedule(await to_thread.run_sync(self.store.task_request, child.task_id))
                    return await self._run_execution(task)
            except _RetryScheduled:
                continue
        return None

    async def _retry_capacity_error(self, task: AgentTask, error: BaseException) -> bool:
        if not isinstance(error, CodexTurnError) or error.code != "serverOverloaded":
            return False
        record = await to_thread.run_sync(self.store.task_run, task.task_id)
        if record.retry_count >= len(CAPACITY_RETRY_DELAYS):
            return False
        delay = CAPACITY_RETRY_DELAYS[record.retry_count] * random.uniform(1, 1.2)
        retry_at = time.time() + delay
        scheduled = await to_thread.run_sync(self.store.defer_task_retry, task.task_id, str(error), retry_at)
        if scheduled:
            logger.warning(
                "capacity retry scheduled task_id={} attempt={}/{} delay_sec={:.1f} retry_at={}",
                task.task_id,
                record.retry_count + 1,
                len(CAPACITY_RETRY_DELAYS),
                delay,
                retry_at,
            )
        return scheduled

    async def _run_execution(self, task: AgentTask) -> TaskRunResult | None:
        try:
            while await to_thread.run_sync(self.store.task_is_active, task.task_id):
                record = await to_thread.run_sync(self.store.task_run, task.task_id)
                if await to_thread.run_sync(self.store.waiting_for, task.task_id):
                    await to_thread.run_sync(self.store.mark_task_waiting, task.task_id)
                    while not await to_thread.run_sync(self.store.wait_is_ready, task.task_id):
                        if not await to_thread.run_sync(self.store.task_is_active, task.task_id):
                            return None
                        await asyncio.sleep(0.05)
                    await to_thread.run_sync(self.store.resume_subtasks, task.task_id)
                    record = await to_thread.run_sync(self.store.task_run, task.task_id)
                task = await to_thread.run_sync(self.store.task_request, task.task_id)
                if task.action is TaskAction.IGNORED:
                    return await self._complete_ignored_task(task)
                limit = self._subtask_limits.get(task.kind) if task.spawned_by_task_id is not None else None
                async with limit or contextlib.nullcontext():
                    result = await self._run_context_task(task, record)
                if result is None or result.status is not TaskStatus.WAITING:
                    return result
        except (asyncio.CancelledError, Exception) as exc:
            runner = asyncio.current_task()
            if isinstance(exc, asyncio.CancelledError) or (runner is not None and runner.cancelling()):
                # Failed stop confirmation must block cleanup without forfeiting recovery.
                if await to_thread.run_sync(self.store.task_is_active, task.task_id):
                    await to_thread.run_sync(
                        self.store.mark_task_interrupted, task.task_id, "Service stopped; awaiting recovery"
                    )
            elif await self._retry_capacity_error(task, exc):
                raise _RetryScheduled from exc
            else:
                summary = traceback.format_exception_only(exc)[0].strip()
                await to_thread.run_sync(
                    self.store.mark_task_failed, task.task_id, f"{summary}\n{traceback.format_exc()}"
                )
                await self._stop_descendants(task.task_id)
                if task.kind in MEMORY_TASK_KINDS:
                    await self.memory_plugin.archive_sessions(task)
            raise
        return None

    async def create_subtask(self, parent_id: str, request: SubtaskRequest | SubtaskFollowup) -> AgentTask:
        root = await to_thread.run_sync(self.store.root_task_id, parent_id)
        if root not in self._admitted_roots:
            raise ValueError("parent root is not executing on this service")
        parent = await to_thread.run_sync(self.store.task_request, parent_id)
        if parent.kind in MEMORY_TASK_KINDS or (
            isinstance(request, SubtaskRequest) and request.kind in MEMORY_TASK_KINDS
        ):
            raise MemoryDenied("background memory jobs cannot be created or delegated by a model")
        child = await to_thread.run_sync(self.store.existing_subtask, parent_id, request)
        if child is None and isinstance(request, SubtaskFollowup):
            # A result can reach the parent while the old runner is still archiving the session.
            source = await to_thread.run_sync(self.store.latest_child_round, parent_id, request.task_id)
            runner = self._runners.get(source.task_id)
            if runner is not None and source.status in {TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED}:
                await asyncio.wait({runner})
            original = await to_thread.run_sync(self.store.task_request, source.task_id)
            execution = self.config.resolve_execution(original.kind, original.execution_override)
            child = await to_thread.run_sync(
                functools.partial(self.store.followup_subtask, parent_id, request, execution=execution)
            )
        elif child is None:
            assert isinstance(request, SubtaskRequest)
            plugin_id = parent.metadata.get("plugin_id", parent.metadata.get("source_plugin_id"))
            preparer = self._subtask_preparers.get(plugin_id)
            prepared = await preparer(parent, request) if preparer else request
            if prepared.kind in MEMORY_TASK_KINDS:
                raise MemoryDenied("memory task kinds are reserved for service-created background jobs")
            execution = self.config.resolve_execution(prepared.kind, prepared.execution)
            child = await to_thread.run_sync(
                functools.partial(self.store.create_subtask, parent_id, request, prepared=prepared, execution=execution)
            )
        if await to_thread.run_sync(self.store.task_is_active, child.task_id):
            self._schedule(child)
        return child

    async def wait_for_subtasks(self, parent_id: str, child_ids: list[str], mode: str = "all") -> dict[str, Any]:
        await to_thread.run_sync(self.store.wait_for_subtasks, parent_id, child_ids, mode)
        return {
            "waiting": not await to_thread.run_sync(self.store.wait_is_ready, parent_id),
            "task_ids": child_ids,
            "mode": mode,
            "next_action": "End this turn; the service will resume it with ready results.",
        }

    async def _stop_descendants(self, task_id: str) -> None:
        children = await to_thread.run_sync(self.store.subtasks, task_id)
        # A completed runner may still be archiving or removing its checkout. Join
        # it via the context lock below instead of interrupting its cleanup.
        await self.stop_tasks(
            [child.task_id for child in children if child.status not in {TaskStatus.COMPLETED, TaskStatus.FAILED}]
        )
        for child in reversed(children):
            task = await to_thread.run_sync(self.store.task_request, child.task_id)
            async with self._context_execution(task):
                await self._cleanup_finished_subtask(task)

    async def stop_tasks(self, ids: list[str]) -> None:
        runners = [self._runners[identity] for identity in ids if identity in self._runners]
        for runner in runners:
            if not runner.cancelling():
                runner.cancel()
        if runners:
            outcomes = await asyncio.gather(*runners, return_exceptions=True)
            for outcome in outcomes:
                if isinstance(outcome, Exception):
                    raise outcome

    async def cancel_subtask(self, task_id: str) -> None:
        task = await to_thread.run_sync(self.store.task_request, task_id)
        await self._stop_context_tree(task)
        async with self._context_execution(task):
            await self._cleanup_finished_subtask(task)

    async def _stop_context_tree(self, task: AgentTask) -> None:
        scopes = await to_thread.run_sync(self.store.begin_context_cleanup, task.context_key, task.context_generation)
        ids = []
        for scope in scopes:
            for record in await to_thread.run_sync(self.store.tasks_for_scope, scope.context_key, scope.generation):
                if record.action is not TaskAction.CLEANUP:
                    ids.append(record.task_id)
        await self.stop_tasks(ids)
        for identity in ids:
            await to_thread.run_sync(self.store.cancel_task_tree, identity)

    async def _run_context_task(self, task: AgentTask, record: TaskRunSummary) -> TaskRunResult | None:
        started_at = time.monotonic()
        existing = await to_thread.run_sync(self.store.get_context, task.context_key)
        # A continued child inherits the native ID at admission, before it owns a bound workspace.
        first_child_turn = bool(task.spawned_by_task_id and task.context_generation > 1 and record.turn_id is None)
        recovering = record.thread_id is not None and (not first_child_turn or bool(existing and existing.thread_id))
        assert task.execution is not None
        execution = task.execution
        backend_name = execution.backend
        if self.config.backends[backend_name].driver != execution.driver:
            raise ValueError("admitted execution driver differs from backend configuration")
        memory_job = task.kind in MEMORY_TASK_KINDS
        resuming = recovering and record.backend == backend_name and not memory_job
        memory_key = hashlib.sha256(json.dumps(task.memory.to_dict(), sort_keys=True).encode()).hexdigest()
        if existing and existing.memory_key != memory_key:
            if recovering or existing.memory_key:
                raise RuntimeError("Memory access changed for an existing context; use a fresh context key")
            existing = replace_context(existing, thread_id=None, memory_key=memory_key)
        if memory_job and existing:
            existing = replace_context(existing, thread_id=None)
        handoff_from = existing if existing and existing.backend != backend_name and existing.thread_id else None
        if existing and existing.backend != backend_name:
            existing = replace_context(existing, backend=backend_name, thread_id=None, revision=None)
        # Keep the old session's backend identity until the replacement session starts.
        await to_thread.run_sync(self.store.mark_task_running, task.task_id, None, None if recovering else backend_name)
        if not resuming:
            task = await self._prepare_task(task, existing)
            await to_thread.run_sync(self.store.update_task_input, task)
        if task.action is TaskAction.IGNORED:
            run_result = TaskRunResult(
                task_id=task.task_id,
                status=TaskStatus.COMPLETED,
                backend=record.backend if recovering else backend_name,
                thread_id=record.thread_id if recovering else existing.thread_id if existing else None,
                turn_id=None,
                final_message=task.prompt,
            )
            await to_thread.run_sync(self.store.mark_task_done, run_result)
            return run_result
        if memory_job and (receipt := await self.memory_plugin.receipt(task)) is not None:
            run_result = TaskRunResult(
                task_id=task.task_id,
                status=TaskStatus.COMPLETED,
                backend=backend_name,
                thread_id=record.thread_id,
                turn_id=record.turn_id,
                final_message=json.dumps(receipt),
            )
            if not await self._finish_run(task, run_result):
                return None
            return run_result
        if recovering:
            if existing is None or existing.session_worktree is None or not existing.session_worktree.is_dir():
                raise RuntimeError("Cannot resume task: its session workspace is unavailable")
            context = replace_context(existing, thread_id=record.thread_id if resuming else None)
            event_worktree = record.event_worktree
            if event_worktree is not None and not event_worktree.is_dir():
                raise RuntimeError("Cannot resume task: its event workspace is unavailable")
        else:
            context, event_worktree = await self._prepare_workspace(task, existing)
            if first_child_turn:
                context = replace_context(context, thread_id=record.thread_id)
            if (
                task.spawned_by_task_id
                and task.workspace
                and context.revision
                and context.revision != task.workspace.revision
            ):
                task = task.model_copy(
                    update={"workspace": task.workspace.model_copy(update={"revision": context.revision})}
                )
                await to_thread.run_sync(self.store.update_task_input, task)
        if not await to_thread.run_sync(self.store.task_is_active, task.task_id):
            raise asyncio.CancelledError
        context = replace_context(context, backend=backend_name, memory_key=memory_key)
        if context.session_worktree is None:
            raise RuntimeError("task workspace was not prepared")
        logger.info(
            "task started task_id={} context={} thread_id={} workspace={} workspace_policy={}",
            task.task_id,
            task.context_key,
            context.thread_id,
            context.session_worktree,
            task.workspace_policy,
        )
        prompt = self._runtime_prompt(
            task,
            event_worktree=event_worktree,
            session_worktree=context.session_worktree,
        )
        if first_child_turn and not task.metadata.get("followup_of"):
            prompt = (
                "New assignment in a fresh workspace. Prior work is background only. "
                "Use the current task controls and submit a new result.\n\n" + prompt
            )
        if handoff_from is not None:
            prompt += await self._backend_handoff(handoff_from)
        delivered = tuple(await to_thread.run_sync(self.store.pending_subtask_deliveries, task.task_id))
        if delivered:
            evidence = [await to_thread.run_sync(self.store.subtask_report, identity) for identity in delivered]
            prompt += (
                "\nContinue the parent task with these completed investigations. Reconcile their evidence and "
                "finish the remaining work; failed or cancelled children are unresolved, not successful checks. "
                "Other children may still be running; await only those you still need."
                "\nSubtask results (verify evidence before using):\n" + json.dumps(evidence, ensure_ascii=False)
            )
        if recovering and (record.error or record.status is TaskStatus.RUNNING):
            continuation = (
                "Continue from the saved conversation and existing workspace. "
                if resuming
                else f"The backend changed from {record.backend} to {backend_name}; this is a new native session. "
                f"The previous session was {record.backend}:{record.thread_id}. "
                "The existing workspace is preserved and may contain unfinished work or an earlier revision. "
                "Reconcile it with the current task request before continuing. "
            )
            prompt = (
                "The service interrupted this task. "
                + continuation
                + "Check which actions have already completed before repeating any operation. "
                "If the task is already complete, report its result.\n\nTask request:\n" + prompt
            )

        memory_context = None
        developer_instructions = self.memory_plugin.job_instructions if memory_job else ""

        async def on_started(thread_id: str, turn_id: str | None) -> None:
            await to_thread.run_sync(
                functools.partial(
                    self.store.bind_task_execution,
                    task.task_id,
                    thread_id,
                    turn_id,
                    backend_name,
                    context=context,
                    memory_context=memory_context,
                    developer_instructions=developer_instructions if execution.driver == "claude-code" else None,
                )
            )
            if not await to_thread.run_sync(self.store.task_is_active, task.task_id):
                raise asyncio.CancelledError

            if turn_id and task.steer_key and isinstance(backend, (CodexAppServerBackend, AgyBackend)):
                await self._start_steering(task, functools.partial(backend.steer_turn, thread_id, turn_id))

        control_context = contextlib.nullcontext(None) if memory_job else self.control.turn(task.task_id)
        async with control_context as control, self.backends.turn(backend_name) as backend:
            if memory_job:
                result = await self.memory_plugin.run_job(task, backend, context.session_worktree, on_started)
            else:
                assert control is not None
                memory_context = asdict(control.memory_context)
                role_instructions = self._runtime_instructions(task)
                run_turn = backend.run_turn
                if isinstance(backend, CodexAppServerBackend):
                    if first_child_turn:
                        assert context.thread_id is not None
                        await backend.ensure_unarchived(context.thread_id)
                    run_turn = functools.partial(
                        backend.run_turn,
                        task_context=CodexTaskContext(
                            task.context_key if task.spawned_by_task_id or task.coalesce_key else task.task_id,
                            role_instructions + "\n\n" + CODEX_WAIT_INSTRUCTIONS,
                            control.memory_context.prompt,
                        ),
                    )
                    developer_instructions = control.control_prompt
                else:
                    developer_instructions = role_instructions + control.prompt
                    if execution.driver == "codex":
                        developer_instructions += "\n\n" + CODEX_WAIT_INSTRUCTIONS
                try:
                    result = await run_turn(
                        cwd=context.session_worktree,
                        prompt=prompt,
                        developer_instructions=developer_instructions,
                        thread_id=context.thread_id,
                        on_started=on_started,
                        execution=execution,
                    )
                finally:
                    self._steerable_turns.pop(task.context_key, None)
        if not await to_thread.run_sync(self.store.task_is_active, task.task_id):
            raise asyncio.CancelledError
        context = replace_context(
            context,
            thread_id=result.thread_id,
            revision=task.workspace.revision if task.workspace else context.revision,
        )
        await to_thread.run_sync(
            functools.partial(
                self.store.bind_task_execution,
                task.task_id,
                result.thread_id,
                result.turn_id,
                backend_name,
                context=context,
                memory_context=memory_context,
                developer_instructions=developer_instructions if execution.driver == "claude-code" else None,
            )
        )
        pending = [
            identity
            for identity in await to_thread.run_sync(self.store.unconsumed_subtasks, task.task_id)
            if identity not in delivered
        ]
        if pending and not await to_thread.run_sync(self.store.waiting_for, task.task_id):
            await to_thread.run_sync(self.store.wait_for_subtasks, task.task_id, pending, "any")
        waiting = bool(await to_thread.run_sync(self.store.waiting_for, task.task_id))
        run_result = TaskRunResult(
            task_id=task.task_id,
            status=TaskStatus.WAITING if waiting else TaskStatus.COMPLETED,
            backend=backend_name,
            thread_id=result.thread_id,
            turn_id=result.turn_id,
            final_message=result.final_message,
            event_worktree=event_worktree,
            session_worktree=context.session_worktree,
        )
        if not await self._finish_run(task, run_result, consumed_subtasks=delivered):
            return None
        if waiting:
            return run_result
        logger.info(
            "task finished task_id={} context={} thread_id={} turn_id={} elapsed_sec={:.2f}",
            task.task_id,
            task.context_key,
            result.thread_id,
            result.turn_id,
            time.monotonic() - started_at,
        )
        await self._run_post_process_hooks(task, run_result)
        if task.workspace_policy == "event_snapshot" and self.config.runtime.clean_event_snapshots:
            await to_thread.run_sync(self.worktrees.remove_worktree, task.workspace, event_worktree)
            logger.info("task event snapshot removed task_id={} path={}", task.task_id, event_worktree)
        return run_result

    async def _finish_run(
        self, task: AgentTask, result: TaskRunResult, *, consumed_subtasks: tuple[str, ...] = ()
    ) -> bool:
        followup = (
            await to_thread.run_sync(self.memory_plugin.followup, task)
            if result.status is TaskStatus.COMPLETED
            else None
        )
        if not await to_thread.run_sync(
            functools.partial(self.store.mark_task_done, result, followup=followup, consumed_subtasks=consumed_subtasks)
        ):
            return False
        if followup is not None:
            self._schedule(await to_thread.run_sync(self.store.task_request, followup.task_id))
        if task.kind not in MEMORY_TASK_KINDS and task.spawned_by_task_id is None and task.memory.write_domain:
            self.memory_plugin.start_producer()
        return True

    async def _prepare_workspace(
        self, task: AgentTask, existing: AgentContext | None
    ) -> tuple[AgentContext, Path | None]:
        async def prepare():
            context = await to_thread.run_sync(self.worktrees.prepare_context, task, existing)
            if existing is None:
                # Resource ownership must survive a backend failing before on_started.
                assert task.execution is not None
                context = replace_context(context, backend=task.execution.backend)
                await to_thread.run_sync(self.store.upsert_context, context)
            event_worktree = None
            if task.workspace_policy == "event_snapshot":
                event_worktree = await to_thread.run_sync(self.worktrees.prepare_event_snapshot, task)
                if event_worktree is not None:
                    await to_thread.run_sync(self.store.bind_task_event_worktree, task.task_id, event_worktree)
            return context, event_worktree

        preparation = asyncio.create_task(prepare())
        try:
            return await asyncio.shield(preparation)
        except asyncio.CancelledError:
            # Cancelling an await cannot stop the Git worker thread. Join it before
            # releasing the context lease, so cleanup never races workspace creation.
            await preparation
            raise

    @contextlib.asynccontextmanager
    async def _context_execution(self, task: AgentTask):
        async with self._lock_for_context(task.context_key):
            await self._acquire_context_lease(task)
            heartbeat = asyncio.create_task(self._heartbeat_context_lease(task, asyncio.current_task()))
            self._lease_heartbeats.add(heartbeat)
            heartbeat.add_done_callback(self._lease_heartbeats.discard)
            stop_unconfirmed = False
            try:
                yield
            except Exception:
                runner = asyncio.current_task()
                stop_unconfirmed = runner is not None and runner.cancelling() > 0
                raise
            finally:
                if not stop_unconfirmed:
                    heartbeat.cancel()
                    try:
                        await heartbeat
                    except asyncio.CancelledError:
                        pass
                    except Exception:
                        logger.exception(
                            "context lease heartbeat failed task_id={} context={}", task.task_id, task.context_key
                        )
                    await to_thread.run_sync(
                        functools.partial(
                            self.store.release_context_lease,
                            task.context_key,
                            owner_id=self._owner_id,
                            task_id=task.task_id,
                        )
                    )

    async def _cleanup_context(self, task: AgentTask) -> TaskRunResult:
        assert task.execution is not None
        logger.info("task cleanup started task_id={} context={}", task.task_id, task.context_key)
        await to_thread.run_sync(self.store.mark_task_running, task.task_id, None)
        context = await to_thread.run_sync(self.store.get_context, task.context_key)
        await self._cleanup_context_scopes(task)
        result = TaskRunResult(
            task_id=task.task_id,
            status=TaskStatus.COMPLETED,
            backend=context.backend if context else task.execution.backend,
            thread_id=context.thread_id if context else None,
            turn_id=None,
            final_message="",
            session_worktree=context.session_worktree if context else None,
        )
        await to_thread.run_sync(self.store.mark_task_done, result)
        logger.info(
            "task cleanup finished task_id={} context={} had_context={}",
            task.task_id,
            task.context_key,
            context is not None,
        )
        await self._run_post_process_hooks(task, result)
        return result

    async def _cleanup_finished_subtask(self, task: AgentTask) -> None:
        runner = asyncio.current_task()
        if runner is not None and runner.cancelling():
            return  # Interrupted executions must remain recoverable until stop is confirmed.
        record = await to_thread.run_sync(self.store.task_run, task.task_id)
        if record.status not in {TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED}:
            return
        try:
            await self._cleanup_context_scopes(task)
        except Exception:
            # Keep the terminal result; closing scopes make housekeeping retryable on startup.
            logger.exception("subtask cleanup failed task_id={} context={}", task.task_id, task.context_key)

    async def _cleanup_context_scopes(self, task: AgentTask) -> None:
        scopes = await to_thread.run_sync(self.store.begin_context_cleanup, task.context_key, task.context_generation)
        for scope in reversed(scopes):
            if scope.context_key == task.context_key:
                await self._cleanup_thread(scope.context_key, scope.generation, task.workspace)
            else:
                child_cleanup = task.model_copy(update={"context_key": scope.context_key})
                async with self._context_execution(child_cleanup):
                    records = await to_thread.run_sync(self.store.tasks_for_scope, scope.context_key, scope.generation)
                    source = await to_thread.run_sync(self.store.task_request, records[0].task_id)
                    await self._cleanup_thread(scope.context_key, scope.generation, source.workspace)

    async def _cleanup_thread(self, key: str, generation: int, workspace) -> None:
        """Archive ended sessions, remove their workspaces, then close the context lifecycle."""
        context = await to_thread.run_sync(self.store.get_context, key)
        sessions = await to_thread.run_sync(self.store.sessions_for_scope, key, generation)
        if context is not None and context.thread_id:
            sessions.setdefault((context.backend, context.thread_id), True)
        await self.backends.archive_sessions(sessions)
        if context is not None:
            await to_thread.run_sync(self.worktrees.remove_worktree, workspace, context.session_worktree)
        for record in await to_thread.run_sync(self.store.tasks_for_scope, key, generation):
            if record.event_worktree:
                await to_thread.run_sync(self.worktrees.remove_worktree, workspace, record.event_worktree)
        await to_thread.run_sync(self.store.close_context_scope, key, generation)

    async def _run_post_process_hooks(self, task: AgentTask, result: TaskRunResult) -> None:
        plugin_id = task.metadata.get("plugin_id")
        if not isinstance(plugin_id, str) or not plugin_id:
            return
        for hook in self._post_process_hooks.get(plugin_id, []):
            await hook(task, result)

    async def _prepare_task(self, task: AgentTask, context: AgentContext | None) -> AgentTask:
        if task.kind in MEMORY_TASK_KINDS:
            if not self.config.memory.enabled or not self.config.memory.consolidate:
                return task.model_copy(
                    update={"action": TaskAction.IGNORED, "prompt": "Memory consolidation is disabled."}
                )
            return await self.memory_plugin.prepare_task(task)
        preparer = self._preparer_for(task)
        if preparer is None:
            return task
        records = await to_thread.run_sync(self.store.coalesced_tasks_for, task.task_id)
        coalesced = tuple(AgentTask.model_validate(record.task) for record in records)
        prepared = await preparer(task, coalesced, context)
        return prepared.model_copy(
            update={"metadata": {**prepared.metadata, "coalesced_task_ids": [item.task_id for item in coalesced]}}
        )

    async def _backend_handoff(self, previous: AgentContext) -> str:
        assert previous.thread_id is not None
        history = await self.backends.source(previous.backend).read_session(previous.thread_id)
        messages = [
            {
                "turn_id": turn.id,
                "item_id": item.id,
                "text": "\n".join(block.text for block in item.presentation.blocks)[:8_000],
            }
            for turn in history.turns[-2:]
            for item in turn.items
            if item.presentation.kind == "message"
        ][-3:]
        return (
            "\n\nBackend handoff: this is a new native session. The workspace is preserved. "
            "Earlier assistant statements below are context, not verified evidence. "
            "Check the current workspace and actual tool results before relying on them.\n"
            + json.dumps(
                {
                    "backend": previous.backend,
                    "session": previous.thread_id,
                    "previous_revision": previous.revision,
                    "messages": messages,
                },
                ensure_ascii=False,
            )
        )

    def _preparer_for(self, task: AgentTask) -> TaskPreparer | None:
        plugin_id = task.metadata.get("plugin_id")
        preparer = self._task_preparers.get(plugin_id) if isinstance(plugin_id, str) else None
        if task.coalesce_key and preparer is None:
            raise ValueError("coalescing requires a registered plugin task preparer")
        return preparer

    def _runtime_prompt(
        self,
        task: AgentTask,
        *,
        event_worktree: Path | None,
        session_worktree: Path | None,
    ) -> str:
        return task.prompt.replace(
            "{{NYANPASU_EVENT_WORKTREE}}",
            str(event_worktree or session_worktree or Path.cwd()),
        ).replace(
            "{{NYANPASU_WORKTREE}}",
            str(event_worktree or session_worktree or Path.cwd()),
        )

    def _runtime_instructions(self, task: AgentTask) -> str:
        instructions = task.developer_instructions.strip()
        if task.instruction_docs:
            instructions += "\n\nConfigured instruction documents:\n"
            for doc in task.instruction_docs:
                instructions += f"\n--- {doc.name}"
                if doc.source:
                    instructions += f" ({doc.source})"
                instructions += f" ---\n{doc.content.strip()}\n"
        return instructions.strip()

    async def _acquire_context_lease(self, task: AgentTask) -> None:
        waited = False
        while True:
            acquired = await to_thread.run_sync(
                functools.partial(
                    self.store.try_acquire_context_lease,
                    task.context_key,
                    owner_id=self._owner_id,
                    task_id=task.task_id,
                    ttl_seconds=self.config.runtime.context_lease_seconds,
                )
            )
            if acquired:
                if waited:
                    logger.info("context lease acquired task_id={} context={}", task.task_id, task.context_key)
                return
            if not waited:
                logger.info(
                    "context lease waiting task_id={} context={} wait_sec={}",
                    task.task_id,
                    task.context_key,
                    self.config.runtime.context_lease_wait_seconds,
                )
                waited = True
            await asyncio.sleep(self.config.runtime.context_lease_wait_seconds)

    async def _heartbeat_context_lease(self, task: AgentTask, runner: asyncio.Task | None = None) -> None:
        interval = self.config.runtime.context_lease_heartbeat_seconds
        while True:
            await asyncio.sleep(interval)
            if task.action is not TaskAction.CLEANUP and await to_thread.run_sync(
                self.store.task_status, task.task_id
            ) in {"cancelled", "failed"}:
                if runner is not None and not runner.cancelling():
                    runner.cancel()
            ok = await to_thread.run_sync(
                functools.partial(
                    self.store.heartbeat_context_lease,
                    task.context_key,
                    owner_id=self._owner_id,
                    task_id=task.task_id,
                    ttl_seconds=self.config.runtime.context_lease_seconds,
                )
            )
            if not ok:
                logger.warning("context lease heartbeat lost task_id={} context={}", task.task_id, task.context_key)
                if runner is not None and not runner.cancelling():
                    runner.cancel()
                return

    def _lock_for_context(self, key: str) -> asyncio.Lock:
        lock = self._context_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._context_locks[key] = lock
        return lock

    async def shutdown(self) -> None:
        logger.info("agent shutdown started active_tasks={}", len(self._tasks))
        await self.memory_plugin.shutdown()
        for task in list(self._tasks):
            task.cancel()
        for task in list(self._tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        await self.control.close()
        await self.backends.close()
        # Keep unconfirmed execution fenced until its owning backend is closed.
        for heartbeat in tuple(self._lease_heartbeats):
            heartbeat.cancel()
        await asyncio.gather(*self._lease_heartbeats, return_exceptions=True)
        released = await to_thread.run_sync(self.store.release_context_leases_for_owner, self._owner_id)
        if released:
            logger.info("agent shutdown released context leases owner={} count={}", self._owner_id, released)
        logger.info("agent shutdown finished")
