from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from unittest.mock import AsyncMock, Mock

import pytest

from nyanpasu.agent import AgentService
from nyanpasu.backends import Backend, Backends
from nyanpasu.codex import CodexAppServerBackend
from nyanpasu.config import (
    ClaudeBackendConfig,
    MemoryConfig,
    ModelSettings,
    NyanpasuConfig,
    PluginsConfig,
    RuntimeConfig,
    TaskPolicy,
    TasksConfig,
)
from nyanpasu.models import DEFAULT_INSTRUCTIONS, AgentContext, AgentTask, RunResult, TaskAction, WorkspaceRef
from nyanpasu.store import StateStore
from nyanpasu.targets import ExecutionOverride, ExecutionTarget
from nyanpasu.transcript.codex import CodexHistorySource

if TYPE_CHECKING:
    from nyanpasu.execution import ExecutionStarted


class FakeCodex:
    def __init__(self, *, new_session_id: str = "thread-1") -> None:
        self.new_session_id = new_session_id
        self.sessions: dict[Path, str] = {}
        self.calls: list[tuple[Path, str | None]] = []
        self.prompts: list[str] = []
        self.instructions: list[str] = []
        self.archived: list[str] = []
        self.executions: list[ExecutionTarget] = []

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
        self.executions.append(execution)
        self.prompts.append(prompt)
        self.instructions.append(developer_instructions)
        self.calls.append((cwd, thread_id))
        if thread_id is None:
            thread_id = self.sessions.setdefault(
                cwd, self.new_session_id if not self.sessions else f"{self.new_session_id}-{len(self.sessions) + 1}"
            )
        if on_started:
            await on_started(thread_id, "turn-1")
        return RunResult(
            thread_id=thread_id,
            turn_id="turn-1",
            final_message="done",
        )

    def runtime_info(self):
        return {"connection": "idle", "diagnostics": []}

    async def read_thread(self, thread_id: str) -> dict:
        return {"id": thread_id}

    async def list_turns(self, thread_id: str, cursor: str | None = None) -> dict:
        return {"data": [], "nextCursor": None}

    async def archive(self, thread_id: str) -> None:
        self.archived.append(thread_id)

    async def close(self) -> None:
        return None


class FakeWorktrees:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.event_paths: list[Path] = []
        self.removed: list[Path] = []

    def prepare_event_snapshot(self, task: AgentTask) -> Path:
        path = self.root / "events" / task.task_id
        path.mkdir(parents=True)
        self.event_paths.append(path)
        return path

    def prepare_context(self, task: AgentTask, existing: AgentContext | None) -> AgentContext:
        path = self.root / task.context_key.replace(":", "-")
        path.mkdir(parents=True, exist_ok=True)
        return AgentContext(
            context_key=task.context_key,
            thread_id=existing.thread_id if existing else None,
            session_worktree=path,
            workspace_key=task.workspace.key if task.workspace else None,
            revision=task.workspace.revision if task.workspace else None,
        )

    def remove_worktree(self, workspace: WorkspaceRef | None, path: Path | None) -> None:
        _ = workspace
        if path is not None:
            self.removed.append(path)


class SlowCodex(FakeCodex):
    def __init__(
        self, started: asyncio.Event, release: asyncio.Event, second_started: asyncio.Event | None = None
    ) -> None:
        super().__init__()
        self.started = started
        self.release = release
        self.second_started = second_started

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
        if not self.calls:
            self.started.set()
        elif self.second_started is not None:
            self.second_started.set()
        await self.release.wait()
        return await super().run_turn(
            cwd=cwd,
            prompt=prompt,
            thread_id=thread_id,
            execution=execution,
            developer_instructions=developer_instructions,
            on_started=on_started,
            output_schema=output_schema,
        )


class CancellableCodex(FakeCodex):
    def __init__(self, started: asyncio.Event) -> None:
        super().__init__()
        self.started = started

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
        _ = cwd, prompt, thread_id
        self.started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


def _config(tmp_path: Path, **limits: int) -> NyanpasuConfig:
    return NyanpasuConfig(
        state_dir=tmp_path / "state",
        memory=MemoryConfig(enabled=False, consolidate=False),
        runtime=RuntimeConfig(
            context_lease_seconds=60,
            context_lease_heartbeat_seconds=1,
            context_lease_wait_seconds=0.01,
            **limits,
        ),
    )


def _with_backend(config: NyanpasuConfig, backend: str) -> NyanpasuConfig:
    return config.model_copy(
        update={"tasks": TasksConfig(defaults=TaskPolicy(execution=ExecutionOverride(backend=backend)))}
    )


def _memory_key(task: AgentTask) -> str:
    return hashlib.sha256(json.dumps(task.memory.to_dict(), sort_keys=True).encode()).hexdigest()


def _task(task_id: str, *, context_key: str = "demo:1", revision: str = "abc") -> AgentTask:
    return AgentTask(
        task_id=task_id,
        action=TaskAction.RUN,
        context_key=context_key,
        prompt="process {{NYANPASU_WORKTREE}}",
        workspace=WorkspaceRef(
            key="owner/repo",
            local_path=Path("/repo"),
            remote="https://example.invalid/repo.git",
            ref="refs/heads/main",
            revision=revision,
        ),
        dedupe_key=task_id,
    )


@pytest.mark.anyio
async def test_agent_reuses_context_thread_and_workspace(tmp_path: Path) -> None:
    config = _config(tmp_path)
    store = StateStore(config.db_path)
    codex = FakeCodex()
    worktrees = FakeWorktrees(tmp_path / "worktrees")
    agent = AgentService(config, store=store, worktrees=worktrees, backends=fake_backends(config, codex))

    await agent.run_now(_task("task-1"))
    await agent.run_now(_task("task-2", revision="def"))

    assert codex.calls == [
        (tmp_path / "worktrees" / "demo-1", None),
        (tmp_path / "worktrees" / "demo-1", "thread-1"),
    ]
    assert str(tmp_path / "worktrees" / "demo-1") in codex.prompts[0]
    context = store.get_context("demo:1")
    assert context is not None
    assert context.thread_id == "thread-1"
    assert context.revision == "def"
    assert worktrees.event_paths == []
    assert worktrees.removed == []
    assert codex.archived == []  # A completed turn still belongs to a reusable context.


@pytest.mark.anyio
async def test_agent_can_opt_into_event_snapshot_workspace(tmp_path: Path) -> None:
    config = _config(tmp_path)
    store = StateStore(config.db_path)
    codex = FakeCodex()
    worktrees = FakeWorktrees(tmp_path / "worktrees")
    agent = AgentService(config, store=store, worktrees=worktrees, backends=fake_backends(config, codex))
    task = _task("task-1").model_copy(
        update={
            "prompt": "process {{NYANPASU_EVENT_WORKTREE}}",
            "workspace_policy": "event_snapshot",
        }
    )

    await agent.run_now(task)

    assert worktrees.event_paths
    assert str(worktrees.event_paths[0]) in codex.prompts[0]
    assert worktrees.removed == worktrees.event_paths


@pytest.mark.anyio
async def test_agent_cleanup_archives_thread_and_deletes_context(tmp_path: Path) -> None:
    config = _config(tmp_path)
    store = StateStore(config.db_path)
    codex = FakeCodex()
    worktrees = FakeWorktrees(tmp_path / "worktrees")
    agent = AgentService(config, store=store, worktrees=worktrees, backends=fake_backends(config, codex))

    await agent.run_now(_task("task-1"))
    await agent.run_now(
        AgentTask(
            task_id="cleanup-1",
            action=TaskAction.CLEANUP,
            context_key="demo:1",
            prompt="",
            workspace=_task("x").workspace,
        )
    )

    assert codex.archived == ["thread-1"]
    assert store.get_context("demo:1") is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("turn_id", "preview", "code", "closed"),
    [
        (None, "", -32600, True),
        ("turn-1", "", -32600, False),
        (None, "prior message", -32600, False),
        (None, "", -32603, False),
    ],
)
async def test_startup_cleans_missing_rollout_only_before_first_turn(
    tmp_path, monkeypatch, turn_id, preview, code, closed
):
    config = _config(tmp_path)
    codex = CodexAppServerBackend(config)
    monkeypatch.setattr(codex, "_ensure_started", AsyncMock())

    async def reply(request):
        assert request["params"]["threadId"] == "session"
        if request["method"] == "thread/archive":
            response = {"error": {"code": code, "message": "no rollout found for thread id session"}}
        else:
            assert request["method"] == "thread/read"
            response = {
                "result": {
                    "thread": {
                        "id": "session",
                        "path": "/sessions/rollout.jsonl",
                        "preview": preview,
                        "status": {"type": "notLoaded"},
                    }
                }
            }
        codex._handle_message({"id": request["id"], **response})

    monkeypatch.setattr(codex, "_write", reply)
    worktrees = FakeWorktrees(tmp_path / "worktrees")
    agent = AgentService(config, worktrees=worktrees, backends=Backends(config, {"codex": Backend(codex, Mock())}))
    task = agent._admit(_task("review"))
    agent.store.record_task(task)
    context = worktrees.prepare_context(task, None)
    agent.store.bind_task_execution(task.task_id, "session", turn_id, context=context)
    agent.store.mark_task_failed(task.task_id, "execution failed")
    agent.store.begin_context_cleanup(task.context_key)
    try:
        await agent.startup()
        assert agent.store.context_scope(task.context_key).lifecycle == ("closed" if closed else "closing")
        assert worktrees.removed == ([context.session_worktree] if closed else [])
        assert agent.store.task_status(task.task_id) == "failed"
        assert [row["turn_id"] for row in agent.store.task_turns(task.task_id)] == ([turn_id] if turn_id else [])
    finally:
        await agent.shutdown()


@pytest.mark.anyio
async def test_context_cleanup_archives_all_sessions_across_backend_changes_before_removing_worktree(tmp_path):
    config = _config(tmp_path)
    codex, claude = FakeCodex(), FakeCodex()
    backends = Backends(
        config,
        {"codex": Backend(codex, Mock()), "claude": Backend(claude, Mock())},
    )

    class Worktrees(FakeWorktrees):
        def remove_worktree(self, workspace, path):
            assert codex.archived == ["thread-1", "thread-3"]
            assert claude.archived == ["thread-2"]
            super().remove_worktree(workspace, path)

    agent = AgentService(config, backends=backends, worktrees=Worktrees(tmp_path / "worktrees"))
    await agent.run_now(_task("task-1"))
    agent.store.bind_task_execution("task-1", "thread-2", "turn-2", "claude")
    agent.store.bind_task_execution("task-1", "thread-3", "turn-3", "codex")
    assert codex.archived == claude.archived == []
    await agent.run_now(_task("cleanup").model_copy(update={"action": TaskAction.CLEANUP}))
    assert agent.store.context_scope("demo:1").lifecycle == "closed"
    assert len(agent.store.task_turns("task-1")) == 3


@pytest.mark.anyio
async def test_agent_coalesces_queued_tasks_for_same_context(tmp_path: Path) -> None:
    config = _config(tmp_path)
    store = StateStore(config.db_path)
    agent = AgentService(
        config,
        store=store,
        worktrees=FakeWorktrees(tmp_path / "worktrees"),
        backends=fake_backends(config, FakeCodex()),
    )
    agent.add_task_preparer("demo", _prepare_demo)
    assert store.record_task(agent._admit(_merge_task("task-1")))

    result = await agent.submit(_merge_task("task-2"))

    assert result["coalesced"] is True
    assert result["coalesced_into"] == "task-1"
    assert store.task_status("task-2") == "completed"


@pytest.mark.anyio
async def test_agent_queues_one_followup_while_context_is_running_and_coalesces_later_tasks(tmp_path: Path) -> None:
    config = _config(tmp_path, concurrency=2)
    store = StateStore(config.db_path)
    started = asyncio.Event()
    second_started = asyncio.Event()
    release = asyncio.Event()
    codex = SlowCodex(started, release, second_started)
    agent = AgentService(
        config, store=store, worktrees=FakeWorktrees(tmp_path / "worktrees"), backends=fake_backends(config, codex)
    )

    agent.add_task_preparer("demo", _prepare_demo)
    result1 = await agent.submit(_merge_task("task-1"))
    await started.wait()
    result2 = await agent.submit(_merge_task("task-2"))
    result3 = await agent.submit(_merge_task("task-3"))
    release.set()
    await second_started.wait()
    while store.task_status("task-2") != "completed":
        await asyncio.sleep(0)

    assert result1["accepted"] is True
    assert result2["accepted"] is True
    assert result2.get("coalesced") is None
    assert result3["coalesced"] is True
    assert result3["coalesced_into"] == "task-2"
    assert store.task_status("task-1") == "completed"
    assert store.task_status("task-2") == "completed"
    assert store.task_status("task-3") == "completed"
    await agent.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("blocked_by", ["context_lock", "context_lease"])
async def test_waiting_context_does_not_consume_execution_capacity(tmp_path: Path, blocked_by: str) -> None:
    config = _config(tmp_path, concurrency=2 if blocked_by == "context_lock" else 1)
    started = {name: asyncio.Event() for name in ("first", "waiting", "independent", "overflow")}
    release = {name: asyncio.Event() for name in started}

    class GatedCodex(FakeCodex):
        async def run_turn(self, **kwargs):
            name = kwargs["prompt"]
            kwargs["thread_id"] = kwargs["thread_id"] or f"thread-{name}"
            result = await super().run_turn(**kwargs)
            started[name].set()
            await release[name].wait()
            return result

    agent = AgentService(
        config,
        worktrees=FakeWorktrees(tmp_path / "worktrees"),
        backends=fake_backends(config, GatedCodex()),
    )

    async def submit(name: str, context_key: str = "demo:1") -> None:
        await agent.submit(_task(name, context_key=context_key).model_copy(update={"prompt": name}))

    try:
        if blocked_by == "context_lock":
            await submit("first")
            await asyncio.wait_for(started["first"].wait(), 2)
        else:
            assert agent.store.try_acquire_context_lease(
                "demo:1", owner_id="another-worker", task_id="first", ttl_seconds=60
            )
        await submit("waiting")
        await submit("independent", "demo:2")
        await asyncio.wait_for(started["independent"].wait(), 2)
        assert not started["waiting"].is_set()

        # Execution still obeys the concurrency limit while another context waits.
        await submit("overflow", "demo:3")
        await asyncio.sleep(0.05)
        assert not started["overflow"].is_set()
        release["independent"].set()
        await asyncio.wait_for(started["overflow"].wait(), 2)
        assert not started["waiting"].is_set()
        release["overflow"].set()

        if blocked_by == "context_lock":
            release["first"].set()
        else:
            agent.store.release_context_lease("demo:1", owner_id="another-worker", task_id="first")
        await asyncio.wait_for(started["waiting"].wait(), 2)
        release["waiting"].set()
        await asyncio.wait_for(asyncio.gather(*agent._tasks), 2)
        assert agent.store.unfinished_tasks() == []
        assert all(agent.store.get_context_lease(key) is None for key in ("demo:1", "demo:2", "demo:3"))
    finally:
        await agent.shutdown()
        agent.store.release_context_lease("demo:1", owner_id="another-worker", task_id="first")


@pytest.mark.anyio
async def test_agent_context_lease_serializes_same_context_across_service_instances(tmp_path: Path) -> None:
    config = _config(tmp_path, concurrency=2)
    store = StateStore(config.db_path)
    first_started = asyncio.Event()
    second_started = asyncio.Event()
    release_first = asyncio.Event()
    release_second = asyncio.Event()
    first_codex = SlowCodex(first_started, release_first)
    second_codex = SlowCodex(second_started, release_second)
    worktrees = FakeWorktrees(tmp_path / "worktrees")
    first_agent = AgentService(config, store=store, worktrees=worktrees, backends=fake_backends(config, first_codex))
    second_agent = AgentService(config, store=store, worktrees=worktrees, backends=fake_backends(config, second_codex))

    first_run = asyncio.create_task(first_agent.run_now(_task("task-1")))
    await first_started.wait()
    second_run = asyncio.create_task(second_agent.run_now(_task("task-2")))
    await asyncio.sleep(0.05)

    assert not second_started.is_set()
    lease = store.get_context_lease("demo:1")
    assert lease is not None
    assert lease.task_id == "task-1"

    release_first.set()
    await first_run
    await second_started.wait()
    lease = store.get_context_lease("demo:1")
    assert lease is not None
    assert lease.task_id == "task-2"
    release_second.set()
    await second_run

    assert store.get_context_lease("demo:1") is None
    await first_agent.shutdown()
    await second_agent.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("conflict", ["closing", "cancelled"])
async def test_rejected_completion_does_not_publish_or_remove_owned_files(tmp_path, monkeypatch, conflict):
    config = _config(tmp_path)
    worktrees = FakeWorktrees(tmp_path / "worktrees")
    agent = AgentService(config, worktrees=worktrees, backends=fake_backends(config, FakeCodex()))
    other = StateStore(config.db_path)
    publish = AsyncMock()
    agent.add_post_process_hook("review", publish)
    task = _task("review").model_copy(
        update={"metadata": {"plugin_id": "review"}, "workspace_policy": "event_snapshot"}
    )
    commit = agent.store.mark_task_done

    def finish(result, *, followup=None, consumed_subtasks=()):
        (snapshot,) = worktrees.event_paths
        (snapshot / "owned.txt").write_text("unfinished work")
        if conflict == "closing":
            record = other.task_run(task.task_id)
            other.begin_context_cleanup(task.context_key, record.context_generation)
        else:
            other.cancel_task_tree(task.task_id)
        committed = commit(result, followup=followup, consumed_subtasks=consumed_subtasks)
        assert not committed
        return committed

    monkeypatch.setattr(agent.store, "mark_task_done", finish)
    try:
        await agent.submit(task)
        await asyncio.wait_for(agent._runners[task.task_id], 2)
        publish.assert_not_called()
        assert other.task_status(task.task_id) != "completed"
        assert worktrees.removed == []
        (snapshot,) = worktrees.event_paths
        assert (snapshot / "owned.txt").read_text() == "unfinished work"
    finally:
        await agent.shutdown()


@pytest.mark.anyio
async def test_heartbeat_keeps_publication_and_snapshot_cleanup_running_after_completion(tmp_path: Path) -> None:
    config = _config(tmp_path)
    config = config.model_copy(
        update={"runtime": config.runtime.model_copy(update={"context_lease_heartbeat_seconds": 0.01})}
    )
    worktrees = FakeWorktrees(tmp_path / "worktrees")
    agent = AgentService(config, worktrees=worktrees, backends=fake_backends(config, FakeCodex()))
    publishing, release = asyncio.Event(), asyncio.Event()
    published = []

    async def publish(task, result):
        assert agent.store.task_status(task.task_id) == "completed"
        (snapshot,) = worktrees.event_paths
        (snapshot / "owned.txt").write_text("completed work")
        publishing.set()
        await release.wait()
        published.append(result.final_message)

    agent.add_post_process_hook("review", publish)
    task = _task("review").model_copy(
        update={"metadata": {"plugin_id": "review"}, "workspace_policy": "event_snapshot"}
    )
    run = asyncio.create_task(agent.run_now(task))
    try:
        await asyncio.wait_for(publishing.wait(), 2)
        lease = agent.store.get_context_lease(task.context_key)
        assert lease is not None
        async with asyncio.timeout(2):
            while True:
                current = agent.store.get_context_lease(task.context_key)
                assert current is not None
                if current.expires_at != lease.expires_at:
                    break
                await asyncio.sleep(0.01)
        assert not run.done()
        (snapshot,) = worktrees.event_paths
        assert (snapshot / "owned.txt").read_text() == "completed work"
        release.set()
        await run
        assert published == ["done"]
        assert worktrees.removed == [snapshot]
        assert agent.store.get_context_lease(task.context_key) is None
    finally:
        release.set()
        await agent.shutdown()


@pytest.mark.anyio
async def test_failed_heartbeat_releases_lease_for_next_task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(tmp_path)
    agent = AgentService(
        config, worktrees=FakeWorktrees(tmp_path / "worktrees"), backends=fake_backends(config, FakeCodex())
    )
    task = _task("first")
    with monkeypatch.context() as patch:
        heartbeat = AsyncMock(side_effect=RuntimeError("can't start new thread"))
        patch.setattr(agent, "_heartbeat_context_lease", heartbeat)
        assert (await agent.run_now(task)).final_message == "done"
        heartbeat.assert_awaited_once()

    assert agent.store.get_context_lease(task.context_key) is None
    async with asyncio.timeout(2):
        assert (await agent.run_now(_task("next"))).final_message == "done"
    await agent.shutdown()


@pytest.mark.anyio
async def test_agent_shutdown_requeues_running_tasks_and_releases_lease(tmp_path: Path) -> None:
    config = _config(tmp_path, concurrency=1)
    store = StateStore(config.db_path)
    started = asyncio.Event()
    agent = AgentService(
        config,
        store=store,
        worktrees=FakeWorktrees(tmp_path / "worktrees"),
        backends=fake_backends(config, CancellableCodex(started)),
    )

    result = await agent.submit(_task("task-1"))
    await started.wait()
    assert result["accepted"] is True
    assert store.task_status("task-1") == "running"
    assert store.get_context_lease("demo:1") is not None

    await agent.shutdown()

    assert store.task_status("task-1") == "queued"
    assert store.get_context_lease("demo:1") is None
    recent = store.recent_tasks()
    assert recent[0].task_id == "task-1"
    assert recent[0].error == "Service stopped; awaiting recovery"


@pytest.mark.anyio
@pytest.mark.parametrize("backend", ["codex", "claude"])
@pytest.mark.parametrize("workspace_policy", ["context", "event_snapshot"])
@pytest.mark.parametrize("switch_backend", [False, True])
async def test_restart_preserves_admitted_execution_and_session_workspace(
    tmp_path: Path, backend, workspace_policy, switch_backend
) -> None:
    config = _config(tmp_path, concurrency=1)
    config = _with_backend(config, backend)
    config = config.model_copy(
        update={
            "backends": {
                **config.backends,
                backend: config.backends[backend].model_copy(
                    update={"defaults": ModelSettings(model="admitted-model", reasoning="high")}
                ),
            }
        }
    )
    admitted_execution = config.resolve_execution()
    started = asyncio.Event()

    class InterruptedBackend(FakeCodex):
        async def run_turn(self, **kwargs):
            await super().run_turn(**kwargs)
            (kwargs["cwd"] / "unfinished.txt").write_text("work in progress")
            started.set()
            await asyncio.Event().wait()

    first_worktrees = FakeWorktrees(tmp_path / "worktrees")
    first = AgentService(
        config, worktrees=first_worktrees, backends=fake_backends(config, InterruptedBackend(), backend)
    )
    request = _task("interrupted").model_copy(
        update={"workspace_policy": workspace_policy, "developer_instructions": "Keep the original role."}
    )
    await first.submit(request)
    await started.wait()
    await first.submit(_task("queued"))
    await first.shutdown()
    assert [task.task_id for task in first.store.unfinished_tasks()] == ["interrupted", "queued"]
    assert first.store.task_run("interrupted").thread_id == "thread-1"
    assert first.store.task_run("interrupted").backend == backend
    original_snapshot = first.store.task_run("interrupted").event_worktree
    if original_snapshot:
        (original_snapshot / "unfinished.txt").write_text("snapshot work in progress")

    if switch_backend:
        config = _with_backend(config, "claude" if backend == "codex" else "codex")
    config = config.model_copy(
        update={
            "backends": {
                name: configured.model_copy(update={"defaults": ModelSettings(model="new-default", reasoning="low")})
                for name, configured in config.backends.items()
            }
        }
    )
    assert config.resolve_execution().model == "new-default"

    class ResumedBackend(FakeCodex):
        async def run_turn(self, **kwargs):
            assert (kwargs["cwd"] / "unfinished.txt").read_text() == "work in progress"
            if original_snapshot:
                assert (original_snapshot / "unfinished.txt").read_text() == "snapshot work in progress"
            return await super().run_turn(**kwargs)

    session_id = "thread-1"
    resumed_backend = ResumedBackend(new_session_id=session_id)
    second_worktrees = FakeWorktrees(tmp_path / "worktrees")
    second_worktrees.prepare_context = Mock(wraps=second_worktrees.prepare_context)
    second = AgentService(config, worktrees=second_worktrees, backends=fake_backends(config, resumed_backend, backend))
    second._prepare_task = AsyncMock(wraps=second._prepare_task)
    await second.startup()
    assert second.store.task_run("queued").backend == backend
    await second.startup()  # Repeated startup must not enqueue the same task twice.
    await asyncio.wait_for(asyncio.gather(*second._tasks), 2)
    await second.shutdown()

    assert [thread for _, thread in resumed_backend.calls] == ["thread-1", session_id]
    assert resumed_backend.instructions == ["", ""]
    assert "Continue from the saved conversation" in resumed_backend.prompts[0]
    assert resumed_backend.executions == [admitted_execution, admitted_execution]
    assert "Continue from the saved conversation" not in resumed_backend.prompts[1]
    assert second_worktrees.event_paths == []  # The interrupted snapshot was reused, not recreated.
    assert [call.args[0].task_id for call in second_worktrees.prepare_context.call_args_list] == ["queued"]
    assert [call.args[0].task_id for call in second._prepare_task.call_args_list] == ["queued"]
    assert second.store.task_status("interrupted") == second.store.task_status("queued") == "completed"
    assert second.store.task_run("interrupted").error is None
    assert second.store.task_run("interrupted").backend == second.store.task_run("queued").backend == backend
    assert second.store.task_run("interrupted").thread_id == second.store.task_run("queued").thread_id == session_id
    assert len(second.store.recent_tasks()) == 2


@pytest.mark.anyio
async def test_interrupted_start_keeps_admitted_backend_after_default_changes(tmp_path: Path):
    original_config = _with_backend(_config(tmp_path), "claude")
    config = _with_backend(original_config, "codex")
    store = StateStore(config.db_path)
    task = _task("interrupted").model_copy(update={"execution": original_config.resolve_execution()})
    workspace = tmp_path / "preserved"
    workspace.mkdir()
    context = AgentContext(
        context_key=task.context_key,
        backend="claude",
        thread_id="old-claude-session",
        memory_key=_memory_key(task),
        session_worktree=workspace,
        workspace_key=None,
        revision=None,
    )
    store.record_task(task)
    store.bind_task_execution(task.task_id, "old-claude-session", "old-turn", "claude", context=context)
    started = asyncio.Event()

    class InterruptedStart(FakeCodex):
        async def run_turn(self, **kwargs):
            assert kwargs["thread_id"] == "old-claude-session"
            assert kwargs["execution"] == task.execution
            started.set()
            await asyncio.Event().wait()

    first = AgentService(config, store=store, backends=fake_backends(config, InterruptedStart(), "claude"))
    await first.startup()
    await asyncio.wait_for(started.wait(), 2)
    await first.shutdown()
    record = store.task_run(task.task_id)
    assert (record.backend, record.thread_id, record.turn_id) == ("claude", "old-claude-session", "old-turn")

    resumed = FakeCodex()
    second = AgentService(config, store=store, backends=fake_backends(config, resumed, "claude"))
    await second.startup()
    await asyncio.wait_for(asyncio.gather(*second._tasks), 2)
    await second.shutdown()
    assert resumed.calls == [(workspace, "old-claude-session")]
    assert resumed.executions == [task.execution]
    record = store.task_run(task.task_id)
    assert (record.backend, record.thread_id, record.turn_id) == ("claude", "old-claude-session", "turn-1")


@pytest.mark.anyio
async def test_recovery_waits_for_live_owner_and_does_not_replay_completed_work(tmp_path: Path) -> None:
    config = _config(tmp_path)
    started, release = asyncio.Event(), asyncio.Event()
    owner = AgentService(
        config,
        worktrees=FakeWorktrees(tmp_path / "worktrees"),
        backends=fake_backends(config, SlowCodex(started, release)),
    )
    candidate_backend = FakeCodex()
    candidate = AgentService(
        config, worktrees=FakeWorktrees(tmp_path / "worktrees"), backends=fake_backends(config, candidate_backend)
    )
    await owner.submit(_task("task"))
    await started.wait()
    await candidate.startup()
    await asyncio.sleep(0.03)
    assert not candidate_backend.calls
    await candidate.shutdown()
    assert owner.store.task_status("task") == "running"
    assert owner.store.task_run("task").error is None
    await candidate.startup()
    release.set()
    await asyncio.wait_for(asyncio.gather(*owner._tasks, *candidate._tasks), 2)
    assert owner.store.task_status("task") == "completed"
    assert not candidate_backend.calls
    await owner.shutdown()
    await candidate.shutdown()


@pytest.mark.anyio
async def test_crash_recovery_waits_for_stale_lease_then_resumes_original_backend(tmp_path: Path) -> None:
    config = _with_backend(_config(tmp_path), "claude")
    state = StateStore(config.db_path)
    task = _task("orphan")
    task = task.model_copy(update={"execution": config.resolve_execution()})
    state.record_task(task)
    state.mark_task_running(task.task_id, None, "claude")
    workspace = tmp_path / "preserved"
    workspace.mkdir()
    context = AgentContext(
        backend="claude",
        context_key=task.context_key,
        thread_id="original-session",
        memory_key=_memory_key(task),
        session_worktree=workspace,
        workspace_key=None,
        revision=None,
    )
    state.bind_task_execution(task.task_id, "original-session", "old-turn", "claude", context=context)
    state.try_acquire_context_lease(task.context_key, owner_id="previous-process", task_id=task.task_id, ttl_seconds=60)
    backend = FakeCodex()
    agent = AgentService(
        config, worktrees=FakeWorktrees(tmp_path / "unused"), backends=fake_backends(config, backend, "claude")
    )
    await agent.startup()
    await asyncio.sleep(0.03)
    assert not backend.calls
    with state._connect() as conn:
        conn.execute("UPDATE context_leases SET expires_at=0")
    await asyncio.wait_for(asyncio.gather(*agent._tasks), 2)
    assert backend.calls == [(workspace, "original-session")]
    assert state.task_run(task.task_id).backend == "claude"
    assert state.task_status(task.task_id) == "completed"
    await agent.shutdown()


@pytest.mark.anyio
async def test_service_startup_recovers_only_unfinished_tasks(tmp_path: Path) -> None:
    from nyanpasu.plugins import PluginRegistry
    from nyanpasu.web import create_app

    config = _config(tmp_path)
    backend = FakeCodex()
    agent = AgentService(
        config, worktrees=FakeWorktrees(tmp_path / "worktrees"), backends=fake_backends(config, backend)
    )
    await agent.run_now(_task("completed"))
    agent.store.record_task(agent._admit(_task("failed")))
    agent.store.mark_task_failed("failed", "real backend failure")
    agent.store.record_task(agent._admit(_task("queued")))
    app = create_app(config, agent=agent, plugin_registry=PluginRegistry())
    async with app.router.lifespan_context(app):
        await asyncio.wait_for(asyncio.gather(*agent._tasks), 2)
    assert len(backend.calls) == 2
    assert agent.store.task_status("queued") == "completed"
    assert agent.store.task_status("failed") == "failed"


@pytest.mark.anyio
async def test_restart_keeps_prepared_request_and_does_not_run_coalesced_children(tmp_path: Path) -> None:
    config = _config(tmp_path, concurrency=1).model_copy(update={"plugins": PluginsConfig(enabled=("demo",))})
    started = asyncio.Event()

    class InterruptedBackend(FakeCodex):
        async def run_turn(self, **kwargs):
            await super().run_turn(**kwargs)
            started.set()
            await asyncio.Event().wait()

    first = AgentService(
        config, worktrees=FakeWorktrees(tmp_path / "worktrees"), backends=fake_backends(config, InterruptedBackend())
    )
    first.add_task_preparer("demo", _prepare_demo)
    first._root_semaphore = asyncio.Semaphore(0)
    await first.submit(_merge_task("parent"))
    await first.submit(_merge_task("child"))
    first._root_semaphore.release()
    await started.wait()
    await first.shutdown()
    backend = FakeCodex()
    second = AgentService(
        config, worktrees=FakeWorktrees(tmp_path / "worktrees"), backends=fake_backends(config, backend)
    )

    async def should_not_prepare(*args):
        raise AssertionError("A started task must use its persisted execution request")

    second.add_task_preparer("demo", should_not_prepare)
    await second.startup()
    await asyncio.wait_for(asyncio.gather(*second._tasks), 2)
    await second.shutdown()
    assert len(backend.calls) == 1
    assert backend.prompts[0].endswith("Task request:\nHandle parent, child")
    assert second.store.task_status("parent") == second.store.task_status("child") == "completed"


@pytest.mark.anyio
@pytest.mark.parametrize("backend", ["codex", "claude", "agy"])
async def test_agent_initializes_only_the_first_native_turn(tmp_path: Path, monkeypatch, backend) -> None:
    config = _with_backend(_config(tmp_path), backend)
    store = StateStore(config.db_path)
    worker = FakeCodex()
    agent = AgentService(
        config,
        store=store,
        worktrees=FakeWorktrees(tmp_path / "worktrees"),
        backends=fake_backends(config, worker, backend),
    )
    recall = AsyncMock(wraps=agent.memory_plugin.context)
    monkeypatch.setattr(agent.memory_plugin, "context", recall)
    task = _task("task-1").model_copy(update={"developer_instructions": "Persistent role."})
    try:
        await agent.run_now(task)
        await agent.run_now(task.model_copy(update={"task_id": "task-2", "dedupe_key": "task-2"}))
        recall.assert_awaited_once()
        first, resumed = worker.instructions
        assert first.startswith(f"{DEFAULT_INSTRUCTIONS}\n\nPersistent role.")
        assert first.count("Nyanpasu task control") == 1
        assert ("yield_time_ms=20000" in first) == (backend == "codex")
        assert resumed == ""
        assert all(DEFAULT_INSTRUCTIONS not in prompt and "Persistent role." not in prompt for prompt in worker.prompts)
        assert worker.calls[1][1] == "thread-1"
        (receipt,) = store.task_turns("task-2")
        assert receipt["memory_context_json"] is None and receipt["developer_instructions"] is None
    finally:
        await agent.shutdown()


def test_legacy_task_uses_builtin_defaults_without_replaying_stored_documents() -> None:
    payload = _task("legacy").model_dump()
    payload["instruction_docs"] = [{"name": "AGENTS.md", "content": "Old project rules."}]
    restored = AgentTask.model_validate(payload)
    assert restored.role_instructions == DEFAULT_INSTRUCTIONS
    assert "instruction_docs" not in restored.model_dump()


def _merge_task(task_id: str) -> AgentTask:
    return _task(task_id).model_copy(update={"coalesce_key": "batch", "metadata": {"plugin_id": "demo"}})


async def _prepare_demo(task: AgentTask, coalesced: tuple[AgentTask, ...], context: AgentContext | None) -> AgentTask:
    return task.model_copy(update={"prompt": "Handle " + ", ".join(item.task_id for item in (task, *coalesced))})


@pytest.mark.anyio
async def test_freeform_tasks_are_not_automatically_merged(tmp_path: Path) -> None:
    config = _config(tmp_path)
    store = StateStore(config.db_path)
    codex = FakeCodex()
    agent = AgentService(
        config, store=store, worktrees=FakeWorktrees(tmp_path / "worktrees"), backends=fake_backends(config, codex)
    )
    agent._root_semaphore = asyncio.Semaphore(0)
    first = await agent.submit(_task("task-1"))
    second = await agent.submit(_task("task-2"))
    assert "coalesced" not in first and "coalesced" not in second
    agent._root_semaphore.release()
    while agent._tasks:
        await asyncio.gather(*agent._tasks)
    assert len(codex.calls) == 2
    await agent.shutdown()


def _review_setup(
    tmp_path: Path,
    monkeypatch,
    *,
    codex: FakeCodex | CodexAppServerBackend | None = None,
    config: NyanpasuConfig | None = None,
):
    import importlib

    from nyanpasu_github_reviewer.models import GitHubReviewerConfig, RepoSettings
    from nyanpasu_github_reviewer.plugin import GitHubReviewerPlugin

    head: dict[str, Any] = {"sha": "head-b"}
    module = importlib.import_module("nyanpasu_github_reviewer.plugin")
    monkeypatch.setattr(module, "_has_skip_review_label", lambda *args: False)
    monkeypatch.setattr(
        module,
        "gh_json",
        lambda *args, **kwargs: {
            "number": 42,
            "state": "OPEN",
            "draft": False,
            "url": "https://github.com/ExampleOrg/ExampleRepo/pull/42",
            "base": {"ref": "main", "sha": "base-a"},
            "head": {"ref": "feature", "sha": head["sha"]},
            "requested_reviewers": [{"login": name} for name in head.get("reviewers", ())],
        },
    )
    plugin = GitHubReviewerPlugin(
        GitHubReviewerConfig(
            repos={"ExampleOrg/ExampleRepo": RepoSettings(local_path=tmp_path / "repo")},
            github_login="review-bot",
            dry_run=True,
        )
    )
    backend = codex or FakeCodex()
    config = config or _config(tmp_path)
    agent = AgentService(
        config,
        worktrees=FakeWorktrees(tmp_path / "worktrees"),
        backends=fake_backends(config, backend, config.resolve_execution("github_reviewer.review").backend),
    )
    monkeypatch.setattr(
        module,
        "build_inventory",
        lambda config, task: {
            "inventory_id": task.workspace.revision,
            "head_sha": task.workspace.revision,
            "base_ref": "main",
            "merge_base_sha": "base-a",
            "files": head.get("files", []),
        },
    )
    plugin.runtime = Mock(config=agent.config)
    monkeypatch.setattr(module, "read_review_dashboard", lambda *args: None)
    agent.add_task_preparer(plugin.id, plugin.prepare_task)
    return agent, plugin, backend, head


def _review_task(plugin, action: str, sha: str) -> AgentTask:
    from nyanpasu_github_reviewer.events import parse_github_event

    event = parse_github_event(
        "pull_request",
        f"{action}-{sha}",
        {
            "action": action,
            "repository": {"full_name": "ExampleOrg/ExampleRepo"},
            "pull_request": {
                "number": 42,
                "html_url": "https://github.com/ExampleOrg/ExampleRepo/pull/42",
                "state": "open",
                "draft": False,
                "base": {"ref": "main"},
                "head": {"ref": "feature", "sha": sha},
            },
        },
        agent_login="review-bot",
    )
    return plugin.event_to_task(event)


@pytest.mark.anyio
@pytest.mark.parametrize("reverse", [False, True])
async def test_reviewer_merged_events_produce_one_coherent_turn(tmp_path: Path, monkeypatch, reverse: bool) -> None:
    agent, plugin, codex, _ = _review_setup(tmp_path, monkeypatch)
    agent._root_semaphore = asyncio.Semaphore(0)
    tasks = [_review_task(plugin, "opened", "head-a"), _review_task(plugin, "synchronize", "head-b")]
    if reverse:
        tasks.reverse()
    await agent.submit(tasks[0])
    merged = await agent.submit(tasks[1])
    assert merged["coalesced"]
    agent._root_semaphore.release()
    await asyncio.gather(*agent._tasks)

    assert len(codex.prompts) == 1
    assert "head-b" in codex.prompts[0]
    assert "head-a" not in codex.prompts[0]
    assert "{{NYANPASU" not in codex.prompts[0]
    assert "coalesced_tasks" not in codex.prompts[0]
    assert codex.prompts[0].count("pull_request_opened") == 1
    assert codex.prompts[0].count("pull_request_synchronize") == 1
    context = agent.store.get_context(tasks[0].context_key)
    assert context is not None and context.revision == "head-b"
    await agent.shutdown()


@pytest.mark.anyio
async def test_reviewer_events_during_review_resume_with_completed_task_head(tmp_path: Path, monkeypatch) -> None:
    started, release = asyncio.Event(), asyncio.Event()
    agent, plugin, codex, head = _review_setup(tmp_path, monkeypatch, codex=SlowCodex(started, release))
    head["sha"] = "head-a"
    first = _review_task(plugin, "opened", "head-a")
    await agent.submit(first)
    await started.wait()
    head["sha"] = "head-b"
    await agent.submit(_review_task(plugin, "synchronize", "head-b"))
    head["sha"] = "head-c"
    merged = await agent.submit(_review_task(plugin, "synchronize", "head-c"))
    assert merged["coalesced"]
    release.set()
    await asyncio.gather(*agent._tasks)

    assert len(codex.prompts) == 2
    assert "head-a" in codex.prompts[0]
    assert "head-c" in codex.prompts[1]
    assert codex.calls[1][1] == "thread-1"
    assert "Nyanpasu task control" in codex.instructions[0]
    assert codex.instructions[1] == ""
    context = agent.store.get_context(first.context_key)
    assert context is not None and context.revision == "head-c"
    await agent.shutdown()


@pytest.mark.anyio
async def test_preparer_can_skip_obsolete_work_without_a_codex_turn(tmp_path: Path) -> None:
    codex = FakeCodex()
    config = _config(tmp_path)
    agent = AgentService(config, worktrees=FakeWorktrees(tmp_path / "worktrees"), backends=fake_backends(config, codex))

    async def skip(task, coalesced, context):
        return task.model_copy(update={"action": TaskAction.IGNORED, "prompt": "PR closed while queued."})

    agent.add_task_preparer("demo", skip)
    result = await agent.run_now(_merge_task("skip"))

    assert result.final_message == "PR closed while queued."
    assert result.turn_id is None and codex.calls == []
    assert agent.store.get_context("demo:1") is None
    assert agent.store.recent_tasks()[0].action is TaskAction.IGNORED
    await agent.shutdown()


def fake_backends(
    config: NyanpasuConfig, execution: FakeCodex | CodexAppServerBackend, name: str = "codex"
) -> Backends:
    return Backends(config, {name: Backend(execution, CodexHistorySource(execution))})


@pytest.mark.anyio
@pytest.mark.parametrize("backend", ["codex", "claude", "agy"])
async def test_capture_instructions_matches_the_actual_backend_call(tmp_path: Path, backend: str):
    config = _with_backend(_config(tmp_path), backend)
    execution = FakeCodex()
    store = StateStore(config.db_path)
    agent = AgentService(
        config,
        store=store,
        worktrees=FakeWorktrees(tmp_path / "worktrees"),
        backends=fake_backends(config, execution, backend),
    )
    task = _task("captured").model_copy(update={"developer_instructions": "Review the required behavior."})
    await agent.run_now(task)
    captured = store.task_turns(task.task_id)[0]["developer_instructions"]
    if backend != "codex":
        assert captured == execution.instructions[0]
        assert captured.startswith(task.role_instructions)
        assert "Nyanpasu task control" in captured
        assert "yield_time_ms=20000" not in captured
    else:
        assert captured is None


@pytest.mark.anyio
@pytest.mark.parametrize("initial_backend", ["codex", "claude"])
async def test_backend_switch_starts_fresh_session_and_preserves_history(
    tmp_path: Path, initial_backend: Literal["codex", "claude"]
):
    from httpx import ASGITransport, AsyncClient

    from nyanpasu.web import create_app

    other_backend: Literal["codex", "claude"] = "claude" if initial_backend == "codex" else "codex"
    store = StateStore(_config(tmp_path).db_path)
    worktrees = FakeWorktrees(tmp_path / "worktrees")
    sessions = set()
    executions = []
    for index, name in enumerate((initial_backend, other_backend, initial_backend)):
        config = _with_backend(_config(tmp_path), name)
        execution = FakeCodex(new_session_id=f"session-{index}")
        executions.append(execution)
        instances: dict[str, Backend] = {name: Backend(execution, CodexHistorySource(execution))}
        if index:
            previous_name = other_backend if name == initial_backend else initial_backend
            previous = executions[index - 1]
            instances[previous_name] = Backend(previous, CodexHistorySource(previous))
        agent = AgentService(config, store=store, worktrees=worktrees, backends=Backends(config, instances))
        try:
            first = await agent.run_now(_task(f"{index}-first"))
            second = await agent.run_now(_task(f"{index}-second"))
            assert first.backend == second.backend == name
            assert first.thread_id == second.thread_id == f"session-{index}"
            sessions.add((name, first.thread_id))
            context = store.get_context("demo:1")
            assert context and context.backend == name and context.thread_id == first.thread_id
            # Each backend gets a fresh session after a switch, then resumes it normally.
            for position, called in enumerate(executions):
                assert called.calls == [
                    (worktrees.root / "demo-1", None),
                    (worktrees.root / "demo-1", f"session-{position}"),
                ]
                assert called.archived == []
            app = create_app(config, agent=agent)
            async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as client:
                rows = (await client.get("/api/sessions")).json()["items"]
                assert {(row["backend"], row["thread_id"]) for row in rows} == sessions
            assert {(task.backend, task.thread_id) for task in store.recent_tasks()} == sessions
            assert worktrees.removed == []
        finally:
            await agent.shutdown()


@pytest.mark.anyio
async def test_reviewer_backend_switch_uses_fresh_review_and_current_model(tmp_path: Path, monkeypatch):
    config = _with_backend(_config(tmp_path), "claude")
    config = config.model_copy(
        update={
            "backends": {
                **config.backends,
                "claude": ClaudeBackendConfig(defaults=ModelSettings(model="claude-test", reasoning="medium")),
            }
        }
    )
    agent, plugin, execution, _ = _review_setup(tmp_path, monkeypatch, config=config)
    plugin.config = plugin.config.model_copy(update={"dry_run": False, "post_reviews": True})
    task = _review_task(plugin, "synchronize", "head-b")
    agent.store.upsert_context(
        AgentContext(
            context_key=task.context_key,
            backend="codex",
            thread_id="old-codex-session",
            session_worktree=tmp_path / "worktrees",
            workspace_key="ExampleOrg/ExampleRepo",
            revision="head-a",
        )
    )
    try:
        result = await agent.run_now(task)
        assert result.backend == "claude" and execution.calls[0][1] is None
        assert execution.executions[0].model == "claude-test"
        assert execution.executions[0].reasoning == "medium"
    finally:
        await agent.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("existing_context", [False, True])
async def test_backend_metadata_before_execution_and_after_coalescing(tmp_path: Path, existing_context):
    from httpx import ASGITransport, AsyncClient

    from nyanpasu.web import create_app

    config = _with_backend(_config(tmp_path), "claude")
    agent = AgentService(config)
    agent._root_semaphore = asyncio.Semaphore(0)  # Keep submissions queued while inspecting their metadata.
    agent.add_task_preparer("demo", _prepare_demo)
    if existing_context:
        agent.store.upsert_context(
            AgentContext(
                context_key="demo:1",
                backend="codex",
                thread_id="codex-session",
                session_worktree=None,
                workspace_key=None,
                revision=None,
            )
        )
    try:
        await agent.submit(_merge_task("queued"))
        assert (await agent.submit(_merge_task("coalesced")))["coalesced_into"] == "queued"
        await agent.submit(_task("ignored").model_copy(update={"action": TaskAction.IGNORED}))
        result = await agent.run_now(_task("ignored-now").model_copy(update={"action": TaskAction.IGNORED}))
        assert result.backend == "claude"
        assert {task.backend for task in agent.store.recent_tasks()} == {"claude"}
        for task_id in ("queued", "coalesced", "ignored", "ignored-now"):
            task = agent.store.find_task_by_dedupe_key(task_id)
            assert task is not None and task.backend == "claude"
        app = create_app(config, agent=agent)
        async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as client:
            assert {task["backend"] for task in (await client.get("/tasks")).json()["tasks"]} == {"claude"}
            assert {task["backend"] for task in (await client.get("/api/tasks")).json()["items"]} == {"claude"}
            # The parent's eventual execution binding is the single authority for a coalesced task.
            agent.store.bind_task_execution("queued", "codex-session", "turn", "codex")
            rows = {task["task_id"]: task for task in (await client.get("/api/tasks")).json()["items"]}
            assert rows["coalesced"]["backend"] == rows["queued"]["backend"] == "codex"
            assert rows["coalesced"]["session_id"] == rows["queued"]["session_id"] == "codex-session"
            task = agent.store.find_task_by_dedupe_key("coalesced")
            assert task is not None and task.backend == "codex"
    finally:
        await agent.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("scenario", ["accepted", "rejected", "different_head", "different_base", "mixed"])
async def test_review_notices_queued_during_preparation_are_steered_as_one_batch(tmp_path, monkeypatch, scenario):
    from nyanpasu_github_reviewer.events import parse_github_event

    preparing, begin, live, finish = (asyncio.Event() for _ in range(4))
    backend = CodexAppServerBackend(_config(tmp_path))
    calls = []

    async def run_turn(*, on_started, prompt, **kwargs):
        calls.append(prompt)
        if len(calls) == 1:
            preparing.set()
            await begin.wait()
        await on_started("thread", str(len(calls)))
        live.set()
        await finish.wait()
        return RunResult(thread_id="thread", turn_id=str(len(calls)), final_message="done")

    send = AsyncMock(return_value=scenario != "rejected")
    monkeypatch.setattr(backend, "run_turn", run_turn)
    monkeypatch.setattr(backend, "steer_turn", send)
    agent, plugin, _, head = _review_setup(tmp_path, monkeypatch, codex=backend)
    assert plugin.config is not None
    plugin.config = plugin.config.model_copy(update={"codenip_skill": tmp_path / "SKILL.md"})
    head["files"] = [{"path": "helper.py"}]
    head["reviewers"] = ["Ada"]
    plugin.bind_runtime(agent)
    opened = _review_task(plugin, "opened", head["sha"])
    pr: dict[str, Any] = {
        "number": 42,
        "html_url": "https://github.com/ExampleOrg/ExampleRepo/pull/42",
        "state": "open",
        "draft": False,
        "base": {"ref": "main", "sha": "base-a"},
        "head": {"ref": "feature", "sha": head["sha"]},
    }

    def notice(identity, reviewer=None):
        data = {"repository": {"full_name": "ExampleOrg/ExampleRepo"}, "pull_request": pr}
        if reviewer:
            data.update(action="review_requested", requested_reviewer={"login": reviewer})
            event_type = "pull_request"
        else:
            data.update(
                action="submitted",
                review={
                    "user": {"login": "dev"},
                    "body": f"@review-bot check {identity}",
                    "html_url": pr["html_url"] + "#" + identity,
                },
            )
            event_type = "pull_request_review"
        return plugin.event_to_task(parse_github_event(event_type, identity, data, agent_login="review-bot"))

    try:
        async with asyncio.timeout(10):
            await agent.submit(opened)
            await preparing.wait()
            await agent.submit(notice("existing", "ada"))
            if scenario == "different_head":
                pr["head"]["sha"] = "head-c"
            if scenario == "different_base":
                pr["base"]["sha"] = "base-b"
            head["reviewers"].append("Lin")
            assert (await agent.submit(notice("new", "Lin")))["coalesced_into"] == "existing"
            assert (await agent.submit(notice("details")))["coalesced_into"] == "existing"
            if scenario == "mixed":
                await agent.submit(_review_task(plugin, "synchronize", "head-b"))
            begin.set()
            await live.wait()
            if scenario in {"accepted", "rejected"}:
                send.assert_awaited_once()
                thread, turn, text = send.await_args_list[0].args
                assert (thread, turn) == ("thread", "1")
                assert "Lin" in text and "Ada" not in text and "ada" not in text
                assert "check details" in text and "#details" in text
                assert calls[0].count("codenip") == 1
                assert "Worktree" not in text and "codenip" not in text
            else:
                send.assert_not_awaited()
            if scenario == "accepted":
                assert (await agent.submit(notice("again", "Ada")))["steered_into"] == opened.task_id
                send.assert_awaited_once()
                assert (await agent.submit(notice("live")))["steered_into"] == opened.task_id
                assert "check live" in send.await_args_list[-1].args[2]
                assert {item.task_id for item in agent.store.coalesced_tasks_for(opened.task_id)} == {
                    "existing",
                    "new",
                    "details",
                    "again",
                    "live",
                }
            finish.set()
            await asyncio.gather(*agent._tasks)
            assert len(calls) == (1 if scenario == "accepted" else 2)
            if scenario != "accepted":
                assert "check details" in calls[1] and "Lin" in calls[1]
    finally:
        await agent.shutdown()
