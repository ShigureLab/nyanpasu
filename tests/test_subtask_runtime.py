from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from nyanpasu.agent import AgentService
from nyanpasu.models import SubtaskFollowup, SubtaskRequest
from tests.test_agent import FakeCodex, FakeWorktrees, _config, _task, fake_backends
from tests.test_git_ops import _git


@pytest.mark.anyio
async def test_children_run_while_parent_runs_and_waits_without_admitting_another_root(tmp_path):
    config = _config(tmp_path, concurrency=1)
    parent_return = asyncio.Event()
    parent_started = asyncio.Event()
    child_started = {name: asyncio.Event() for name in ("one", "two")}
    child_release = asyncio.Event()
    resumed = asyncio.Event()
    other_started = asyncio.Event()

    class Backend(FakeCodex):
        async def run_turn(self, **kwargs):
            result = await super().run_turn(**kwargs)
            prompt = kwargs["prompt"]
            if prompt.startswith("parent") and kwargs["thread_id"] is None:
                parent_started.set()
                await parent_return.wait()
            elif prompt.startswith("parent") or "Subtask results" in prompt:
                resumed.set()
            elif prompt.startswith("other"):
                other_started.set()
            else:
                name = "one" if prompt.startswith("one") else "two"
                child_started[name].set()
                await child_release.wait()
            return result

    agent = AgentService(
        config, worktrees=FakeWorktrees(tmp_path / "worktrees"), backends=fake_backends(config, Backend())
    )
    try:
        await agent.submit(_task("parent").model_copy(update={"prompt": "parent"}))
        await asyncio.wait_for(parent_started.wait(), 2)
        children = [
            await agent.create_subtask("parent", SubtaskRequest(request_key=name, prompt=name))
            for name in child_started
        ]
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in child_started.values())), 2)
        await agent.submit(_task("other", context_key="demo:other").model_copy(update={"prompt": "other"}))
        await agent.wait_for_subtasks("parent", [child.task_id for child in children])
        parent_return.set()
        await wait_status(agent, "parent", "waiting")
        assert not other_started.is_set()
        child_release.set()
        await asyncio.wait_for(resumed.wait(), 2)
        await asyncio.wait_for(other_started.wait(), 2)
        await wait_status(agent, "parent", "completed")
        assert all(agent.store.task_status(child.task_id) == "completed" for child in children)
    finally:
        await agent.shutdown()


@pytest.mark.anyio
async def test_turn_capacity_refills_across_roots_and_subtask_kinds(tmp_path):
    config = _config(tmp_path, concurrency=2, turn_concurrency=4)
    parents = {name: asyncio.Event() for name in ("parent-one", "parent-two")}
    started = {name: asyncio.Event() for name in ("fast", "slow", "next")}
    release = {name: asyncio.Event() for name in started}

    class Backend(FakeCodex):
        async def run_turn(self, **kwargs):
            result = await super().run_turn(**kwargs)
            prompt = kwargs["prompt"]
            if prompt in parents:
                parents[prompt].set()
                await asyncio.Event().wait()
            else:
                started[prompt].set()
                await release[prompt].wait()
            return result

    agent = AgentService(
        config, worktrees=FakeWorktrees(tmp_path / "worktrees"), backends=fake_backends(config, Backend())
    )
    try:
        for name in parents:
            await agent.submit(_task(name, context_key=name).model_copy(update={"prompt": name}))
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in parents.values())), 15)
        fast = await agent.create_subtask("parent-one", SubtaskRequest(request_key="fast", prompt="fast"))
        slow = await agent.create_subtask("parent-two", SubtaskRequest(request_key="slow", prompt="slow"))
        await asyncio.wait_for(asyncio.gather(started["fast"].wait(), started["slow"].wait()), 15)
        refill = await agent.create_subtask(
            "parent-two", SubtaskRequest(request_key="next", prompt="next", kind="review")
        )
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(started["next"].wait(), 0.1)
        assert agent.store.task_status(refill.task_id) == "queued"

        release["fast"].set()
        await asyncio.wait_for(started["next"].wait(), 15)
        assert agent.store.task_status(slow.task_id) == "running"
        release["slow"].set()
        release["next"].set()
        for child in (fast, slow, refill):
            await wait_status(agent, child.task_id, "completed")
    finally:
        await agent.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("cancel_first", [False, True])
async def test_cleanup_stops_child_before_removing_its_workspace(tmp_path, cancel_first):
    from nyanpasu.models import TaskAction

    config = _config(tmp_path, concurrency=1)
    parent_started, child_started, child_stopped = (asyncio.Event() for _ in range(3))

    class Backend(FakeCodex):
        async def run_turn(self, **kwargs):
            await super().run_turn(**kwargs)
            if kwargs["prompt"].startswith("parent"):
                parent_started.set()
                await asyncio.Event().wait()
            child_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                (kwargs["cwd"] / "stopped").write_text("yes")
                child_stopped.set()

    class Worktrees(FakeWorktrees):
        def remove_worktree(self, workspace, path):
            assert child_stopped.is_set()
            super().remove_worktree(workspace, path)

    worktrees = Worktrees(tmp_path / "worktrees")
    agent = AgentService(config, worktrees=worktrees, backends=fake_backends(config, Backend()))
    try:
        await agent.submit(_task("parent").model_copy(update={"prompt": "parent"}))
        await asyncio.wait_for(parent_started.wait(), 2)
        child = await agent.create_subtask("parent", SubtaskRequest(request_key="child", prompt="child"))
        await asyncio.wait_for(child_started.wait(), 2)
        if cancel_first:
            await agent.control.dispatch("parent", "cancel", {"task_ids": [child.task_id]})
            assert agent.store.task_status(child.task_id) == "cancelled"
            assert agent.store.get_context(child.context_key) is None
            assert agent.store.context_scope(child.context_key).lifecycle == "closed"
            assert len(worktrees.removed) == 1
        cleanup = _task("cleanup").model_copy(update={"action": TaskAction.CLEANUP})
        await agent.submit(cleanup)
        await wait_status(agent, "cleanup", "completed")
        assert agent.store.context_scope(child.context_key).lifecycle == "closed"
        assert agent.store.context_scope("demo:1").lifecycle == "closed"
        assert agent.store.task_status("parent") == agent.store.task_status(child.task_id) == "cancelled"
        assert len(worktrees.removed) == 2
    finally:
        await agent.shutdown()


async def wait_status(agent: AgentService, task_id: str, status: str):
    async with asyncio.timeout(15):
        while agent.store.task_status(task_id) != status:
            await asyncio.sleep(0.005)


async def wait_closed(agent: AgentService, context_key: str):
    async with asyncio.timeout(15):
        while agent.store.context_scope(context_key).lifecycle != "closed":
            await asyncio.sleep(0.005)


@pytest.mark.anyio
async def test_parent_follows_up_after_delivery_on_the_original_commit_and_thread(tmp_path):
    from nyanpasu.config import TaskPolicy
    from nyanpasu.models import WorkspaceRef
    from nyanpasu.targets import ExecutionOverride

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(["init"], repo)
    _git(["config", "user.name", "Test"], repo)
    _git(["config", "user.email", "test@example.com"], repo)
    (repo / "source").write_text("original")
    _git(["add", "source"], repo)
    _git(["commit", "-m", "initial"], repo)
    revision = _git(["rev-parse", "HEAD"], repo).stdout.strip()
    config = _config(tmp_path)
    config.tasks.kinds["subtask"] = TaskPolicy(execution=ExecutionOverride(reasoning="xhigh"))
    delivered = []
    children = []

    class Backend(FakeCodex):
        async def run_turn(self, **kwargs):
            result = await super().run_turn(**kwargs)
            prompt = kwargs["prompt"]
            if prompt == "parent":
                await agent.control.dispatch(
                    "parent",
                    "create",
                    {
                        "request_key": "inspect",
                        "prompt": "Inspect source",
                        "execution": {"model": "worker-model"},
                    },
                )
            elif prompt in {"Inspect source", "Check that assumption"}:
                cwd = kwargs["cwd"]
                children.append((cwd, result.thread_id, kwargs["thread_id"]))
                assert (cwd / "source").read_text() == "original"
                assert not (cwd / "temporary").exists()
                (cwd / "temporary").touch()
                return result.model_copy(update={"final_message": prompt + " done"})
            else:
                (report,) = json.loads(prompt.split("Subtask results (verify evidence before using):\n")[1])
                delivered.append(report)
                if len(delivered) == 1:
                    config.tasks.kinds["subtask"] = TaskPolicy(execution=ExecutionOverride(reasoning="high"))
                    (repo / "source").write_text("changed on branch")
                    _git(["commit", "-am", "advance"], repo)
                    request = {"task_id": report["task_id"], "request_key": "check", "message": "Check that assumption"}
                    receipt = await agent.control.dispatch("parent", "followup", request)
                    await agent.control.dispatch("parent", "await", {"task_ids": [receipt["task_id"]]})
            return result

    backend = Backend()
    agent = AgentService(config, backends=fake_backends(config, backend))
    try:
        await agent.submit(
            _task("parent").model_copy(
                update={
                    "prompt": "parent",
                    "workspace": WorkspaceRef(key="repo", local_path=repo),
                }
            )
        )
        await wait_status(agent, "parent", "completed")
        original, followup = delivered
        assert followup["followup_of"] == original["task_id"] != followup["task_id"]
        assert original["revision"] == followup["revision"] == revision
        targets = [execution for execution in backend.executions if execution.model == "worker-model"]
        assert [execution.reasoning for execution in targets] == ["xhigh", "high"]
        assert [r["result"]["summary"] for r in delivered] == ["Inspect source done", "Check that assumption done"]
        (cwd, thread, initial), (restored_cwd, restored_thread, resumed) = children
        assert initial is None and thread == resumed == restored_thread and cwd == restored_cwd
        await wait_closed(agent, agent.store.task_request(followup["task_id"]).context_key)
        assert not cwd.exists()
        assert agent.store.subtask_result(original["task_id"]) == original["result"]
    finally:
        await agent.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("stage", ["admitted", "checkout", "running"])
async def test_restart_of_followup_resumes_saved_child(tmp_path, stage):
    from nyanpasu.models import TaskRunResult, TaskStatus

    config = _config(tmp_path)
    backend = FakeCodex()
    worktrees = FakeWorktrees(tmp_path / "worktrees")
    agent = AgentService(config, worktrees=worktrees, backends=fake_backends(config, backend))
    store = agent.store
    execution = config.resolve_execution()
    store.record_task(_task("parent").model_copy(update={"execution": execution}))
    store.mark_task_running("parent", None)
    first = store.create_subtask("parent", SubtaskRequest(request_key="one", prompt="Original"), execution=execution)
    store.mark_task_done(
        TaskRunResult(
            task_id=first.task_id,
            status=TaskStatus.COMPLETED,
            thread_id="saved-child",
            turn_id="original-turn",
            final_message="Original report",
        )
    )
    store.close_context_scope(first.context_key, first.context_generation)
    second = store.followup_subtask(
        "parent", SubtaskFollowup(task_id=first.task_id, request_key="two", message="Clarify"), execution=execution
    )
    if stage == "checkout":
        # Simulate shutdown after the checkout was registered, before the native turn started.
        await agent._prepare_workspace(second, None)
    store.wait_for_subtasks("parent", [second.task_id])
    store.mark_task_waiting("parent")
    if stage == "running":
        started = asyncio.Event()

        class Interrupted(FakeCodex):
            async def run_turn(self, **kwargs):
                result = await super().run_turn(**kwargs)
                if kwargs["prompt"] == "Clarify":
                    assert kwargs["thread_id"] == "saved-child"
                    (kwargs["cwd"] / "in-progress").write_text("saved")
                    started.set()
                    await asyncio.Event().wait()
                return result

        interrupted = AgentService(config, worktrees=worktrees, backends=fake_backends(config, Interrupted()))
        try:
            await interrupted.startup()
            await asyncio.wait_for(started.wait(), 5)
        finally:
            await interrupted.shutdown()
    try:
        await agent.startup()
        await wait_status(agent, "parent", "completed")
        assert store.task_status(second.task_id) == "completed"
        # Only the child had a saved session. The new parent still needs its request.
        (initial,) = [i for i, (_, thread) in enumerate(backend.calls) if thread is None]
        assert backend.prompts[initial].startswith(f"process {backend.calls[initial][0]}")
        assert "Subtask results" in backend.prompts[initial]
        ((cwd, _),) = [call for call in backend.calls if call[1] == "saved-child"]
        if stage == "running":
            assert (cwd / "in-progress").read_text() == "saved"
        assert store.subtask_report(first.task_id)["result"]["summary"] == "Original report"
        assert store.subtask_report(second.task_id)["result"]["summary"] == "done"
    finally:
        await agent.shutdown()


@pytest.mark.anyio
async def test_fast_child_is_delivered_even_without_explicit_wait(tmp_path):
    config = _config(tmp_path, concurrency=1)
    parent_started, parent_release = asyncio.Event(), asyncio.Event()
    continuation = []
    request = "Inspect the two call sites."

    class Backend(FakeCodex):
        async def run_turn(self, **kwargs):
            result = await super().run_turn(**kwargs)
            if kwargs["prompt"] == request:
                parent_started.set()
                await parent_release.wait()
            elif "Subtask results" in kwargs["prompt"]:
                assert kwargs["thread_id"] == "thread-1"
                assert "The service interrupted" not in kwargs["prompt"]
                continuation.append(kwargs["prompt"])
                (kwargs["cwd"] / "reconciled").write_text("parent continued")
            return result

    agent = AgentService(
        config, worktrees=FakeWorktrees(tmp_path / "worktrees"), backends=fake_backends(config, Backend())
    )
    try:
        await agent.submit(_task("parent").model_copy(update={"prompt": request}))
        await asyncio.wait_for(parent_started.wait(), 2)
        child = await agent.create_subtask("parent", SubtaskRequest(request_key="fast", prompt="fast"))
        await wait_status(agent, child.task_id, "completed")
        parent_release.set()
        await wait_status(agent, "parent", "completed")
        assert len(continuation) == 1
        assert request not in continuation[0]
        assert child.task_id in continuation[0]
        assert agent.store.unconsumed_subtasks("parent") == []
        context = agent.store.get_context("demo:1")
        assert context is not None and context.session_worktree is not None
        assert (context.session_worktree / "reconciled").read_text() == "parent continued"
    finally:
        await agent.shutdown()


@pytest.mark.anyio
async def test_any_resumes_with_one_child_while_other_keeps_running(tmp_path):
    config = _config(tmp_path, concurrency=1)
    started, release = asyncio.Event(), asyncio.Event()
    slow_release = asyncio.Event()
    deliveries = []

    class Backend(FakeCodex):
        async def run_turn(self, **kwargs):
            result = await super().run_turn(**kwargs)
            prompt = kwargs["prompt"]
            if prompt == "parent":
                started.set()
                await release.wait()
            elif prompt == "slow":
                await slow_release.wait()
            elif "Subtask results" in prompt:
                evidence = json.loads(prompt.split("Subtask results (verify evidence before using):\n")[1])
                deliveries.append([item["task_id"] for item in evidence])
                if len(deliveries) == 1:
                    assert agent.store.task_status(slow.task_id) == "running"
                    slow_release.set()
            return result

    agent = AgentService(
        config, worktrees=FakeWorktrees(tmp_path / "worktrees"), backends=fake_backends(config, Backend())
    )
    try:
        await agent.submit(_task("parent").model_copy(update={"prompt": "parent"}))
        await asyncio.wait_for(started.wait(), 2)
        slow = await agent.create_subtask("parent", SubtaskRequest(request_key="slow", prompt="slow"))
        fast = await agent.create_subtask("parent", SubtaskRequest(request_key="fast", prompt="fast"))
        await wait_status(agent, slow.task_id, "running")
        await wait_status(agent, fast.task_id, "completed")
        receipt = await agent.control.dispatch(
            "parent", "await", {"task_ids": [slow.task_id, fast.task_id], "mode": "any"}
        )
        assert receipt["waiting"] is False and receipt["mode"] == "any"
        release.set()
        await wait_status(agent, "parent", "completed")
        assert deliveries == [[fast.task_id], [slow.task_id]]
    finally:
        await agent.shutdown()


@pytest.mark.anyio
async def test_restart_during_delivery_replays_until_parent_success(tmp_path):
    config = _config(tmp_path, concurrency=1)
    started, release, consuming = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Interrupted(FakeCodex):
        async def run_turn(self, **kwargs):
            result = await super().run_turn(**kwargs)
            if kwargs["prompt"] == "parent":
                started.set()
                await release.wait()
            elif "Subtask results" in kwargs["prompt"]:
                consuming.set()
                await asyncio.Event().wait()
            return result

    first = AgentService(
        config, worktrees=FakeWorktrees(tmp_path / "worktrees"), backends=fake_backends(config, Interrupted())
    )
    try:
        await first.submit(_task("parent").model_copy(update={"prompt": "parent"}))
        await asyncio.wait_for(started.wait(), 2)
        child = await first.create_subtask("parent", SubtaskRequest(request_key="child", prompt="child"))
        await wait_status(first, child.task_id, "completed")
        release.set()
        await asyncio.wait_for(consuming.wait(), 2)
    finally:
        await first.shutdown()
    assert first.store.pending_subtask_deliveries("parent") == [child.task_id]
    backend = FakeCodex()
    second = AgentService(
        config, worktrees=FakeWorktrees(tmp_path / "worktrees"), backends=fake_backends(config, backend)
    )
    try:
        await second.startup()
        await wait_status(second, "parent", "completed")
        assert len(backend.prompts) == 1
        assert child.task_id in backend.prompts[0] and "The service interrupted" in backend.prompts[0]
        assert second.store.pending_subtask_deliveries("parent") == []
        assert second.store.unconsumed_subtasks("parent") == []
    finally:
        await second.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("turn_finished", [False, True])
@pytest.mark.parametrize("interrupt_fails", [False, True])
async def test_restart_restores_waiting_tree_once_and_preserves_workspaces(tmp_path, turn_finished, interrupt_fails):
    config = _config(tmp_path, concurrency=1)
    parent_started, child_started = asyncio.Event(), asyncio.Event()

    class Interrupted(FakeCodex):
        async def run_turn(self, **kwargs):
            result = await super().run_turn(**kwargs)
            try:
                if kwargs["prompt"] == "parent":
                    parent_started.set()
                    await parent_release.wait()
                    return result
                (kwargs["cwd"] / "unfinished").write_text("keep")
                child_started.set()
                await asyncio.Event().wait()
                return result
            except asyncio.CancelledError:
                if interrupt_fails:
                    raise RuntimeError("Cannot confirm backend stopped") from None
                raise

    parent_release = asyncio.Event()
    first = AgentService(
        config, worktrees=FakeWorktrees(tmp_path / "worktrees"), backends=fake_backends(config, Interrupted())
    )
    await first.submit(_task("parent").model_copy(update={"prompt": "parent"}))
    await parent_started.wait()
    child = await first.create_subtask("parent", SubtaskRequest(request_key="child", prompt="child"))
    await child_started.wait()
    await first.wait_for_subtasks("parent", [child.task_id])
    if turn_finished:
        parent_release.set()
        await wait_status(first, "parent", "waiting")
    await first.shutdown()
    parent_context = first.store.get_context("demo:1")
    assert parent_context is not None

    class Recovered(FakeCodex):
        async def run_turn(self, **kwargs):
            if kwargs["cwd"] == parent_context.session_worktree:
                assert second.store.task_status(child.task_id) == "completed"
                evidence = json.loads(kwargs["prompt"].split("Subtask results (verify evidence before using):\n")[1])
                assert evidence[0]["result"] == {"summary": "done", "artifacts": [], "data": {}}
            else:
                assert (kwargs["cwd"] / "unfinished").read_text() == "keep"
            return await super().run_turn(**kwargs)

    backend = Recovered()
    second = AgentService(
        config, worktrees=FakeWorktrees(tmp_path / "worktrees"), backends=fake_backends(config, backend)
    )
    try:
        await second.startup()
        await wait_status(second, "parent", "completed")
        assert second.store.task_status(child.task_id) == "completed"
        assert len(backend.calls) == 2
        await wait_closed(second, child.context_key)
        assert second.store.get_context(child.context_key) is None
        assert any("Subtask results" in prompt for prompt in backend.prompts)
    finally:
        await second.shutdown()


@pytest.mark.anyio
async def test_control_cli_scopes_calls_freezes_evidence_and_revokes_capability(tmp_path, monkeypatch):
    import shlex
    from pathlib import Path

    from nyanpasu.task_control import call_control

    config = _config(tmp_path, concurrency=1)
    started, release = asyncio.Event(), asyncio.Event()

    class Backend(FakeCodex):
        async def run_turn(self, **kwargs):
            result = await super().run_turn(**kwargs)
            started.set()
            await release.wait()
            return result

    backend = Backend()
    agent = AgentService(
        config, worktrees=FakeWorktrees(tmp_path / "worktrees"), backends=fake_backends(config, backend)
    )
    try:
        await agent.submit(_task("parent"))
        await started.wait()
        command = next(line for line in backend.instructions[0].splitlines() if line.startswith("Pipe a JSON"))
        argv = shlex.split(command.split("request to: ")[1])
        (control,) = agent.control.path.parent.glob("*.json")
        assert str(control) not in command
        capability = json.loads(control.read_text())
        proc = await asyncio.create_subprocess_exec(
            *argv,
            env={"NYANPASU_CONTROL_FILE": str(control)},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        output, _ = await proc.communicate(
            json.dumps({"action": "create", "input": {"request_key": "design", "prompt": "child"}}).encode()
        )
        assert proc.returncode == 0
        child_id = json.loads(output)["task_id"]
        await wait_status(agent, child_id, "running")
        async with asyncio.timeout(3):
            while (context := agent.store.get_context(agent.store.task_request(child_id).context_key)) is None:
                await asyncio.sleep(0.005)
        assert context.session_worktree is not None
        evidence = context.session_worktree / "evidence.json"
        evidence.write_text('{"observed":"failure reproduced"}')
        with pytest.raises(ValueError, match="descendants"):
            await agent.control.dispatch(child_id, "cancel", {"task_ids": ["parent"]})
        destination = config.state_dir / "artifacts" / "subtasks" / child_id
        with pytest.raises(ValueError, match="inside"):
            await agent.control.dispatch(
                child_id, "complete", {"summary": "invalid later file", "artifacts": ["evidence.json", str(control)]}
            )
        assert list(destination.glob("*")) == []
        assert agent.store.subtask_result(child_id) is None

        def unavailable_store(*args):
            raise OSError("result store unavailable")

        with monkeypatch.context() as patch:
            patch.setattr(agent.store, "record_subtask_result", unavailable_store)
            with pytest.raises(OSError, match="result store unavailable"):
                await agent.control.dispatch(
                    child_id, "complete", {"summary": "reproduced", "artifacts": ["evidence.json"]}
                )
        assert list(destination.glob("*")) == []
        completion = {"summary": "reproduced", "artifacts": ["evidence.json"], "data": {"line": 42}}
        receipt = await agent.control.dispatch(child_id, "complete", completion)
        result = agent.store.subtask_result(child_id)
        assert result is not None
        assert result["data"] == completion["data"]
        assert receipt == {"frozen": True, "artifacts": result["artifacts"]}
        assert await agent.control.dispatch(child_id, "complete", completion) == receipt
        evidence.write_text("changed later")
        assert Path(result["artifacts"][0]["path"]).read_text() == '{"observed":"failure reproduced"}'
        with pytest.raises(ValueError, match="frozen"):
            await agent.control.dispatch(child_id, "complete", {"summary": "different", "artifacts": ["evidence.json"]})
        assert list(destination.iterdir()) == [Path(result["artifacts"][0]["path"])]
        with pytest.raises(ValueError, match="inside"):
            await agent.control.dispatch(child_id, "complete", {"summary": "escape", "artifacts": [str(control)]})
        await agent.wait_for_subtasks("parent", [child_id])
        release.set()
        await wait_status(agent, "parent", "completed")
        assert agent.store.subtask_result(child_id) == result
        assert not control.exists()
        # A copy of an old capability also fails after its native turn has ended.
        old = tmp_path / "old.json"
        old.write_text(json.dumps(capability))
        with pytest.raises(ValueError, match="expired"):
            await asyncio.to_thread(call_control, old, {"action": "inspect"})
    finally:
        await agent.shutdown()


@pytest.mark.anyio
async def test_failed_cleanup_is_retried_after_restart_without_resuming_children(tmp_path):
    from nyanpasu.models import TaskAction

    config = _config(tmp_path, concurrency=1)
    worktrees = FakeWorktrees(tmp_path / "worktrees")

    class CannotArchive(FakeCodex):
        async def archive(self, thread_id):
            raise RuntimeError("archive unavailable")

    first = AgentService(config, worktrees=worktrees, backends=fake_backends(config, CannotArchive()))
    await first.run_now(_task("parent"))
    await first.submit(_task("cleanup").model_copy(update={"action": TaskAction.CLEANUP}))
    await wait_status(first, "cleanup", "failed")
    assert first.store.context_scope("demo:1").lifecycle == "closing"
    assert worktrees.removed == []
    await first.shutdown()
    backend = FakeCodex()
    second = AgentService(config, worktrees=worktrees, backends=fake_backends(config, backend))
    try:
        await second.startup()
        async with asyncio.timeout(3):
            while second.store.context_scope("demo:1").lifecycle != "closed":
                await asyncio.sleep(0.005)
        assert backend.calls == []
        assert len(worktrees.removed) == 1
    finally:
        await second.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("workspace_policy", ["context", "event_snapshot"])
async def test_cleanup_joins_workspace_creation_before_removing_files(tmp_path, workspace_policy):
    from threading import Event

    from nyanpasu.models import TaskAction

    config = _config(tmp_path, concurrency=1)
    started, release, finished = Event(), Event(), Event()

    class Worktrees(FakeWorktrees):
        def finish_creation(self, path):
            started.set()
            assert release.wait(3)
            (path / "late-write").write_text("created")
            finished.set()

        def prepare_context(self, task, existing):
            context = super().prepare_context(task, existing)
            if workspace_policy == "context":
                self.finish_creation(context.session_worktree)
            return context

        def prepare_event_snapshot(self, task):
            path = super().prepare_event_snapshot(task)
            self.finish_creation(path)
            return path

        def remove_worktree(self, workspace, path):
            assert finished.is_set()
            super().remove_worktree(workspace, path)

    worktrees, backend = Worktrees(tmp_path / "worktrees"), FakeCodex()
    agent = AgentService(config, worktrees=worktrees, backends=fake_backends(config, backend))
    try:
        await agent.submit(_task("parent").model_copy(update={"workspace_policy": workspace_policy}))
        assert await asyncio.to_thread(started.wait, 2)
        await agent.submit(_task("cleanup").model_copy(update={"action": TaskAction.CLEANUP}))
        async with asyncio.timeout(3):
            while not agent._runners["parent"].cancelling():
                await asyncio.sleep(0.005)
        assert agent.store.get_context_lease("demo:1") is not None
        assert not finished.is_set()
        release.set()
        await wait_status(agent, "cleanup", "completed")
        assert len(worktrees.removed) == (2 if workspace_policy == "event_snapshot" else 1)
        assert set(worktrees.event_paths).issubset(worktrees.removed)
        assert backend.calls == []
        assert agent.store.task_status("parent") == "cancelled"
    finally:
        release.set()
        await agent.shutdown()


@pytest.mark.anyio
async def test_backend_start_failure_keeps_workspace_owned_for_cleanup(tmp_path):
    from nyanpasu.models import TaskAction

    class CannotStart(FakeCodex):
        async def run_turn(self, **kwargs):
            raise RuntimeError("backend unavailable")

    config = _config(tmp_path)
    worktrees = FakeWorktrees(tmp_path / "worktrees")
    agent = AgentService(config, worktrees=worktrees, backends=fake_backends(config, CannotStart()))
    try:
        with pytest.raises(RuntimeError, match="backend unavailable"):
            await agent.run_now(_task("parent"))
        await agent.run_now(_task("cleanup").model_copy(update={"action": TaskAction.CLEANUP}))
        assert len(worktrees.removed) == 1
        assert agent.store.get_context("demo:1") is None
    finally:
        await agent.shutdown()


@pytest.mark.anyio
async def test_workspace_free_parent_and_child_use_separate_scratch_directories(tmp_path):
    config = _config(tmp_path)
    started = {name: asyncio.Event() for name in ("parent", "child")}
    directories = {}

    class Backend(FakeCodex):
        async def run_turn(self, **kwargs):
            await super().run_turn(**kwargs)
            name = kwargs["prompt"]
            directories[name] = kwargs["cwd"]
            started[name].set()
            await asyncio.Event().wait()

    agent = AgentService(config, backends=fake_backends(config, Backend()))
    try:
        await agent.submit(_task("parent").model_copy(update={"workspace": None, "prompt": "parent"}))
        await asyncio.wait_for(started["parent"].wait(), 3)
        (directories["parent"] / "parent-artifact.txt").write_text("parent-only evidence")
        child = await agent.create_subtask("parent", SubtaskRequest(request_key="child", prompt="child"))
        await asyncio.wait_for(started["child"].wait(), 3)
        assert child.workspace is None
        assert directories["parent"] != directories["child"]
        for directory in directories.values():
            assert directory != Path.cwd()
            assert directory.is_dir()
            assert directory.parent == config.state_dir / "scratch"
        assert not (directories["child"] / "parent-artifact.txt").exists()
        assert [item.task_id for item in agent.store.subtasks("parent")] == [child.task_id]
    finally:
        await agent.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("outcome", ["completed", "failed", "cancelled"])
async def test_terminal_child_releases_real_worktree_and_preserves_evidence(tmp_path, outcome):
    from nyanpasu.models import WorkspaceRef

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(["init"], repo)
    _git(["config", "user.name", "Test"], repo)
    _git(["config", "user.email", "test@example.invalid"], repo)
    (repo / "source.txt").write_text("source")
    _git(["add", "."], repo)
    _git(["commit", "-m", "Initial"], repo)
    revision = _git(["rev-parse", "HEAD"], repo).stdout.strip()
    config = _config(tmp_path)
    parent_started, parent_release, child_started, child_release, frozen = (asyncio.Event() for _ in range(5))
    evidence = {}
    directories = {}

    class Backend(FakeCodex):
        async def run_turn(self, **kwargs):
            result = await super().run_turn(**kwargs)
            if kwargs["prompt"] == "parent":
                directories["parent"] = kwargs["cwd"]
                parent_started.set()
                await parent_release.wait()
            elif kwargs["prompt"] == "child":
                directory = directories["child"] = kwargs["cwd"]
                child_started.set()
                await child_release.wait()
                (directory / "evidence.json").write_text('{"verified":true}')
                receipt = await agent.control.dispatch(
                    child.task_id, "complete", {"summary": "verified", "artifacts": ["evidence.json"]}
                )
                evidence.update(summary="verified", artifacts=receipt["artifacts"], data={})
                frozen.set()
                if outcome == "failed":
                    raise RuntimeError("child failed after saving evidence")
                if outcome == "cancelled":
                    await asyncio.Event().wait()
            return result

    backend = Backend()
    agent = AgentService(config, backends=fake_backends(config, backend))
    try:
        await agent.submit(
            _task("parent").model_copy(
                update={"prompt": "parent", "workspace": WorkspaceRef(key="repo", local_path=repo, revision=revision)}
            )
        )
        await asyncio.wait_for(parent_started.wait(), 3)
        assignment = SubtaskRequest(request_key="child", prompt="child", inputs={"catalog": "dispatch-only"})
        child = await agent.create_subtask("parent", assignment)
        await asyncio.wait_for(child_started.wait(), 3)
        for directory in directories.values():
            assert (directory / ".git").is_file()
            assert _git(["rev-parse", "--git-common-dir"], directory).stdout.strip() == str(repo / ".git")
        child_session = agent.store.get_context(child.context_key)
        assert child_session is not None
        child_release.set()
        await asyncio.wait_for(frozen.wait(), 3)
        if outcome == "cancelled":
            await agent.control.dispatch("parent", "cancel", {"task_ids": [child.task_id]})
        await wait_status(agent, child.task_id, outcome)
        await wait_closed(agent, child.context_key)
        assert not directories["child"].exists()
        assert directories["parent"].is_dir()
        assert str(directories["child"]) not in _git(["worktree", "list", "--porcelain"], repo).stdout
        assert child_session.thread_id in backend.archived
        assert agent.store.get_context(child.context_key) is None
        assert agent.store.subtask_result(child.task_id) == evidence
        assert Path(evidence["artifacts"][0]["path"]).read_text() == '{"verified":true}'
        assert agent.store.task_turns(child.task_id)
        replay = await agent.control.dispatch("parent", "create", assignment.model_dump())
        assert replay["task_id"] == child.task_id and replay["result"] == evidence
        assert replay["request_key"] == assignment.request_key and replay["revision"] == revision
        assert "inputs" not in replay and replay["status"] == outcome
        assert (await agent.control.dispatch("parent", "inspect", {"task_id": child.task_id})) == {
            **replay,
            "input_keys": ["catalog"],
        }
        assert not directories["child"].exists()
        parent_release.set()
        await wait_status(agent, "parent", "completed")
        reports = json.loads(backend.prompts[-1].split("Subtask results (verify evidence before using):\n")[1])
        assert reports == [replay]
        if outcome == "failed":
            assert "child failed after saving evidence" in replay["error"]
        assert agent.store.unconsumed_subtasks("parent") == []
    finally:
        await agent.shutdown()


@pytest.mark.anyio
async def test_startup_retries_failed_subtask_cleanup_without_replaying_execution(tmp_path):
    config = _config(tmp_path)
    started, release = asyncio.Event(), asyncio.Event()

    class Backend(FakeCodex):
        async def run_turn(self, **kwargs):
            result = await super().run_turn(**kwargs)
            if kwargs["prompt"] == "parent":
                started.set()
                await release.wait()
            return result

        async def archive(self, thread_id):
            raise RuntimeError("archive unavailable")

    first = AgentService(
        config, worktrees=FakeWorktrees(tmp_path / "worktrees"), backends=fake_backends(config, Backend())
    )
    try:
        await first.submit(_task("parent").model_copy(update={"prompt": "parent"}))
        await asyncio.wait_for(started.wait(), 3)
        child = await first.create_subtask("parent", SubtaskRequest(request_key="child", prompt="child"))
        await wait_status(first, child.task_id, "completed")
        release.set()
        await wait_status(first, "parent", "completed")
    finally:
        await first.shutdown()
    assert first.store.get_context(child.context_key) is not None
    result = first.store.subtask_result(child.task_id)
    backend = FakeCodex()
    worktrees = FakeWorktrees(tmp_path / "worktrees")
    second = AgentService(config, worktrees=worktrees, backends=fake_backends(config, backend))
    try:
        await second.startup()
        await wait_closed(second, child.context_key)
        assert second.store.task_status(child.task_id) == "completed"
        assert second.store.subtask_result(child.task_id) == result
        assert second.store.get_context("demo:1") is not None
        assert len(worktrees.removed) == 1
        assert backend.calls == []
    finally:
        await second.shutdown()


@pytest.mark.anyio
async def test_parent_failure_stops_and_reclaims_nested_children(tmp_path):
    config = _config(tmp_path)
    started = {name: asyncio.Event() for name in ("parent", "child", "grandchild")}
    fail_parent = asyncio.Event()
    stopped = set()

    class Backend(FakeCodex):
        async def run_turn(self, **kwargs):
            await super().run_turn(**kwargs)
            name = kwargs["prompt"]
            started[name].set()
            if name == "parent":
                await fail_parent.wait()
                raise RuntimeError("parent failed")
            try:
                await asyncio.Event().wait()
            finally:
                stopped.add(name)

    backend = Backend()
    agent = AgentService(
        config, worktrees=FakeWorktrees(tmp_path / "worktrees"), backends=fake_backends(config, backend)
    )
    try:
        await agent.submit(_task("parent").model_copy(update={"prompt": "parent"}))
        await asyncio.wait_for(started["parent"].wait(), 3)
        child = await agent.create_subtask("parent", SubtaskRequest(request_key="child", prompt="child"))
        await asyncio.wait_for(started["child"].wait(), 3)
        grandchild = await agent.create_subtask(
            child.task_id, SubtaskRequest(request_key="grandchild", prompt="grandchild")
        )
        await asyncio.wait_for(started["grandchild"].wait(), 3)
        fail_parent.set()
        await wait_status(agent, "parent", "failed")
        for task in (child, grandchild):
            await wait_closed(agent, task.context_key)
            assert agent.store.task_status(task.task_id) == "cancelled"
            assert agent.store.get_context(task.context_key) is None
        assert stopped == {"child", "grandchild"}
        assert len(backend.archived) == 2
        assert agent.store.get_context("demo:1") is not None
    finally:
        await agent.shutdown()
