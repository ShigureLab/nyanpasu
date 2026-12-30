from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from nyanpasu_memory.store import MemoryAccess

from nyanpasu.agent import AgentService
from nyanpasu.config import TaskPolicy
from nyanpasu.models import PersistentSubtask
from nyanpasu.store import StateStore
from nyanpasu.web import WebPluginRuntime
from nyanpasu_github_reviewer.models import GitHubReviewerConfig
from nyanpasu_github_reviewer.plugin import GitHubReviewerPlugin
from nyanpasu_github_reviewer.scope import build_inventory
from tests.test_agent import FakeCodex, FakeWorktrees, _config, fake_backends
from tests.test_review_scope import codenip_skill, scoped_task
from tests.test_subtask_state import CONFIG, finish, request, root


@pytest.mark.anyio
async def test_codenip_session_survives_restart_but_uses_new_checkout_and_assignment(tmp_path):
    task, git, _, _ = scoped_task(tmp_path)
    config = _config(tmp_path)
    skill, _ = codenip_skill(tmp_path)
    config.tasks.kinds["github_reviewer.codenip"] = TaskPolicy(execution={"model": "reviewer"})
    assert task.workspace is not None
    repo = task.workspace.local_path
    runs = []
    checkouts = []

    class Backend(FakeCodex):
        async def run_turn(self, **kwargs):
            result = await super().run_turn(**kwargs)
            prompt = kwargs["prompt"]
            if prompt == "review":
                request = {
                    "purpose": "codenip",
                    "request_key": "check",
                    "prompt": "Select rules",
                    "inputs": {"review_files": ["helper.py"]},
                }
                child = await agent.control.dispatch(task.task_id, "create", request)
                await agent.control.dispatch(task.task_id, "await", {"task_ids": [child["task_id"]]})
            elif "Pinned assignment:" in prompt:
                cwd = kwargs["cwd"]
                checkouts.append((cwd, kwargs["thread_id"], (cwd / "helper.py").read_text()))
                assert not (cwd / "temporary").exists()
                (cwd / "temporary").touch()
                return result.model_copy(update={"final_message": head})
            return result

    previous = git("rev-parse", "HEAD^")
    for index in (1, 2):
        if index == 2:
            (repo / "helper.py").write_text("def helper(): return 2\n")
            git("commit", "-am", "revise helper")
        head = git("rev-parse", "HEAD")
        task = task.model_copy(
            update={
                "task_id": f"review-{index}",
                "workspace": task.workspace.model_copy(update={"revision": head}),
                "metadata": {"plugin_id": "github_reviewer", "pull_request": {"head_sha": head, "base_ref": "main"}},
            }
        )
        inventory = build_inventory(config, task)
        task = task.model_copy(
            update={"metadata": {**task.metadata, "review_inventory": inventory, "review_from_sha": previous}}
        )
        backend = Backend()
        agent = AgentService(config, backends=fake_backends(config, backend))
        plugin = GitHubReviewerPlugin(GitHubReviewerConfig(codenip_skill=skill))
        plugin.runtime = WebPluginRuntime(config=config, app=None, agent=agent)
        plugin.state_store = agent.store
        agent.add_subtask_preparer(plugin.id, plugin.prepare_subtask)
        try:
            await asyncio.wait_for(agent.run_now(task), 15)
            (record,) = agent.store.subtasks(task.task_id)
            runs.append(record)
            assert record.status == "completed" and record.thread_id in backend.archived
            assert not checkouts[-1][0].exists()
            delivery = json.loads(backend.prompts[-1].split("Subtask results (verify evidence before using):\n")[1])
            assert [item["result"]["summary"] for item in delivery] == [head]
            assignment = json.loads(backend.prompts[1].split("Pinned assignment:\n")[1])
            assert assignment["source"]["head_sha"] == head and assignment["review_from_sha"] == previous
            assert backend.prompts[1].startswith("New assignment") == (index == 2)
            previous = head
        finally:
            await agent.shutdown()

    first, second = runs
    assert first.task_id != second.task_id and first.context_key == second.context_key
    assert first.thread_id == second.thread_id
    assert checkouts == [
        (checkouts[0][0], None, "def helper(): return 1\n"),
        (checkouts[0][0], first.thread_id, "def helper(): return 2\n"),
    ]


def test_persistent_worker_follows_role_across_owners_without_extending_control(tmp_path):
    store = StateStore(tmp_path / "state.db")
    execution = CONFIG.resolve_execution("subtask")

    def worker(owner, rule):
        prepared = PersistentSubtask(
            request_key=rule, prompt="Check", purpose="rule", identity_input="rule_id", inputs={"rule_id": rule}
        )
        return store.create_subtask(owner.task_id, request(rule), prepared=prepared, execution=execution)

    first = root(store)
    old = store.create_subtask(first.task_id, request(), execution=execution)
    store.mark_task_running(old.task_id, None)
    a, b = worker(old, "A"), worker(old, "B")
    for task in (a, b, old):
        finish(store, task)
        store.close_context_scope(task.context_key, task.context_generation)
    finish(store, first)
    second = root(store, "revision")
    new = store.create_subtask(second.task_id, request(), execution=execution)
    store.mark_task_running(new.task_id, None)
    assert new.context_key != old.context_key
    assert not store.subtasks(new.task_id, previous_rounds=True)
    with ThreadPoolExecutor(max_workers=4) as workers:
        retries = list(workers.map(lambda _: worker(new, "A"), range(4)))
    current = retries[0]
    assert all(task == current for task in retries)
    assert current.context_key == a.context_key != b.context_key
    assert current.context_generation == 2 and current.spawned_by_task_id == new.task_id
    assert "followup_of" not in current.metadata
    assert store.context_scope(current.context_key).parent_context_key == new.context_key
    assert store.begin_context_cleanup(a.context_key, a.context_generation) == []
    assert [r.task_id for r in store.subtasks(new.task_id, previous_rounds=True)] == [current.task_id]
    with pytest.raises(ValueError, match="direct child"):
        store.latest_child_round(old.task_id, a.task_id)
    with pytest.raises(ValueError, match="direct child"):
        store.latest_child_round(new.task_id, a.task_id)
    assert worker(new, "C").context_key not in {a.context_key, b.context_key}
    assert {s.context_key for s in store.begin_context_cleanup(new.context_key)} >= {new.context_key, a.context_key}


@pytest.mark.parametrize(
    "change", ["compatible", "reopen", "other-context", "backend", "memory", "failed", "cancelled", "unprepared"]
)
def test_role_session_boundaries(tmp_path, change):
    store = StateStore(tmp_path / "state.db")
    first = root(store)
    execution = CONFIG.resolve_execution("subtask")
    prepared = PersistentSubtask(**request().model_dump())
    # Existing assignments from before the upgrade can be found without a second session registry.
    child = store.create_subtask(first.task_id, request(), execution=execution)
    store.bind_task_execution(child.task_id, "child", "turn")
    if change == "failed":
        store.mark_task_failed(child.task_id, "timeout")
    elif change == "cancelled":
        store.cancel_task_tree(child.task_id)
    else:
        finish(store, child)
    store.close_context_scope(child.context_key, child.context_generation)
    finish(store, first)
    if change == "reopen":
        store.begin_context_cleanup(first.context_key)
        store.close_context_scope(first.context_key, first.context_generation)
    if change == "backend":
        execution = execution.model_copy(update={"backend": "other"})
    second = first.model_copy(
        update={
            "task_id": "second",
            "context_key": "pr:2" if change == "other-context" else first.context_key,
            "memory": MemoryAccess(("public",)) if change == "memory" else first.memory,
        }
    )
    store.record_task(second)
    store.mark_task_running(second.task_id, None)
    fresh = store.create_subtask(
        second.task_id, request(), execution=execution, prepared=None if change == "unprepared" else prepared
    )
    if change == "compatible":
        assert fresh.context_key == child.context_key and store.task_run(fresh.task_id).thread_id == "child"
        parallel = store.create_subtask(second.task_id, request("parallel"), execution=execution, prepared=prepared)
        assert parallel.context_key != fresh.context_key and store.task_run(parallel.task_id).thread_id is None
    else:
        assert fresh.context_key != child.context_key and store.task_run(fresh.task_id).thread_id is None


@pytest.mark.anyio
async def test_codenip_reselects_and_only_resumes_matching_rules(tmp_path):
    task, _, _, _ = scoped_task(tmp_path)
    config = _config(tmp_path)
    for role in ("codenip", "codenip-rule"):
        config.tasks.kinds[f"github_reviewer.{role}"] = TaskPolicy(execution={"model": "reviewer"})
    skill, _ = codenip_skill(tmp_path)
    task = task.model_copy(update={"metadata": {**task.metadata, "review_inventory": build_inventory(config, task)}})
    sessions = {}
    generations = {}

    class Backend(FakeCodex):
        async def run_turn(self, **kwargs):
            result = await super().run_turn(**kwargs)
            prompt = kwargs["prompt"]
            if "Subtask results" in prompt:
                return result
            if prompt == "review":
                await agent.control.dispatch(
                    task.task_id,
                    "create",
                    {
                        "request_key": "route",
                        "purpose": "codenip",
                        "prompt": "Select rules",
                        "inputs": {"review_files": ["helper.py"]},
                    },
                )
            elif "Available Codenip rules:" in prompt:
                (owner,) = agent.store.subtasks(task.task_id)
                assert agent.store.task_request(owner.task_id).metadata["inputs"]["codenip_selection"] is None
                await agent.control.dispatch(owner.task_id, "codenip-dispatch", {"rule_ids": rules})
            return result

    backend = Backend()
    agent = AgentService(
        config, worktrees=FakeWorktrees(tmp_path / "worktrees"), backends=fake_backends(config, backend)
    )
    plugin = GitHubReviewerPlugin(GitHubReviewerConfig(codenip_skill=skill))
    plugin.runtime = WebPluginRuntime(config=config, app=None, agent=agent)
    plugin.state_store = agent.store
    agent.add_task_control_tools(plugin.id, plugin.task_control_tools())
    agent.add_subtask_preparer(plugin.id, plugin.prepare_subtask)
    try:
        for index, rules in enumerate((["PR001", "REF001"], ["REF001"], ["PR001"])):
            task = task.model_copy(update={"task_id": f"review-{index}"})
            await asyncio.wait_for(agent.run_now(task), 10)
            owner, *workers = agent.store.subtasks(task.task_id)
            assert owner.status == "completed"
            assert agent.store.task_request(owner.task_id).metadata["inputs"]["codenip_selection"] == rules
            assert len(workers) == len(rules)
            for run in (owner, *workers):
                saved = agent.store.task_request(run.task_id)
                name = saved.metadata["inputs"].get("rule_id", "coordinator")
                assert run.status == "completed" and name in [*rules, "coordinator"]
                assert run.thread_id and run.thread_id == sessions.setdefault(name, run.thread_id)
                generations[name] = generations.get(name, 0) + 1
                assert run.context_generation == generations[name]
        assert len(set(sessions.values())) == 3
    finally:
        await agent.shutdown()
