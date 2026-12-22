from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from nyanpasu.config import NyanpasuConfig
from nyanpasu.models import (
    AgentTask,
    SubtaskFollowup,
    SubtaskRequest,
    TaskAction,
    TaskRunResult,
    TaskStatus,
    WorkspaceRef,
)
from nyanpasu.store import StateStore
from tests.schema_v6 import revert_to_v6

CONFIG = NyanpasuConfig()


def root(store: StateStore, name: str = "review") -> AgentTask:
    task = AgentTask(
        task_id=name, context_key="pr:1", action=TaskAction.RUN, prompt="Review", execution=CONFIG.resolve_execution()
    )
    store.record_task(task)
    store.mark_task_running(name, None)
    return store.task_request(name)


def request(key: str = "design") -> SubtaskRequest:
    return SubtaskRequest(request_key=key, prompt="Design from the requirements", developer_instructions="Fresh input")


def finish(store: StateStore, task: AgentTask) -> None:
    store.mark_task_done(
        TaskRunResult(
            task_id=task.task_id, status=TaskStatus.COMPLETED, thread_id="child", turn_id="turn", final_message=""
        )
    )


def test_followups_serialize_per_session_and_keys_survive_restart(tmp_path):
    store = StateStore(tmp_path / "state.db")
    parent = root(store)
    execution = CONFIG.resolve_execution("subtask")
    child = store.create_subtask(parent.task_id, request(), execution=execution)
    follow = SubtaskFollowup(task_id=child.task_id, request_key="check", message="Verify the original assumption")
    with pytest.raises(ValueError, match="still active"):
        store.followup_subtask(parent.task_id, follow, execution=execution)
    finish(store, child)
    with pytest.raises(ValueError, match="cleanup"):
        store.followup_subtask(parent.task_id, follow, execution=execution)
    store.close_context_scope(child.context_key, child.context_generation)
    with pytest.raises(ValueError, match="direct child"):
        store.followup_subtask(root(store, "other").task_id, follow, execution=execution)
    with pytest.raises(ValueError, match="backend has changed"):
        store.followup_subtask(parent.task_id, follow, execution=execution.model_copy(update={"backend": "claude"}))
    with ThreadPoolExecutor(max_workers=4) as workers:
        rounds = list(
            workers.map(lambda _: store.followup_subtask(parent.task_id, follow, execution=execution), range(8))
        )
    second = rounds[0]
    assert all(item == second for item in rounds)
    assert second.task_id != child.task_id and second.context_key == child.context_key
    assert second.context_generation == child.context_generation + 1
    assert second.execution == child.execution and second.developer_instructions == child.developer_instructions
    restarted = StateStore(store.db_path)
    assert restarted.followup_subtask(parent.task_id, follow, execution=execution) == second
    assert restarted.task_run(second.task_id).thread_id == restarted.task_run(child.task_id).thread_id
    with pytest.raises(ValueError, match="different input"):
        restarted.followup_subtask(
            parent.task_id, follow.model_copy(update={"message": "Changed question"}), execution=execution
        )
    with pytest.raises(ValueError, match="different input"):
        restarted.create_subtask(parent.task_id, request("check"), execution=CONFIG.resolve_execution())
    another = follow.model_copy(update={"request_key": "again"})
    with pytest.raises(ValueError, match="still active"):
        restarted.followup_subtask(parent.task_id, another, execution=execution)
    assert restarted.begin_context_cleanup(child.context_key, child.context_generation) == []
    finish(restarted, second)
    restarted.close_context_scope(second.context_key, second.context_generation)
    third = restarted.followup_subtask(parent.task_id, another, execution=execution)
    assert third.metadata["followup_of"] == second.task_id


def test_continued_coordinator_can_follow_its_original_worker(tmp_path):
    store = StateStore(tmp_path / "state.db")
    parent = root(store)
    execution = CONFIG.resolve_execution("subtask")
    coordinator = store.create_subtask(parent.task_id, request("coordinator"), execution=execution)
    store.mark_task_running(coordinator.task_id, None)
    worker = store.create_subtask(coordinator.task_id, request("worker"), execution=execution)
    for task in (worker, coordinator):
        finish(store, task)
        store.close_context_scope(task.context_key, task.context_generation)
    continued = store.followup_subtask(
        parent.task_id,
        SubtaskFollowup(task_id=coordinator.task_id, request_key="clarify", message="Recheck the worker's evidence"),
        execution=execution,
    )
    store.mark_task_running(continued.task_id, None)
    assert [r.task_id for r in store.subtasks(continued.task_id, previous_rounds=True)] == [worker.task_id]
    recheck = SubtaskFollowup(task_id=worker.task_id, request_key="recheck", message="Which condition applies?")
    with pytest.raises(ValueError, match="direct child"):
        store.followup_subtask(parent.task_id, recheck, execution=execution)
    latest = store.followup_subtask(continued.task_id, recheck, execution=execution)
    assert latest.spawned_by_task_id == continued.task_id and latest.context_key == worker.context_key
    assert store.context_scope(latest.context_key).parent_generation == continued.context_generation
    assert store.unconsumed_subtasks(continued.task_id) == [latest.task_id]
    closed = store.begin_context_cleanup(continued.context_key, continued.context_generation)
    assert {c.context_key for c in closed} == {continued.context_key, worker.context_key}


@pytest.mark.parametrize("terminal", ["completed", "failed", "cancelled"])
def test_terminal_child_persists_cleanup_intent_with_its_result(tmp_path, terminal):
    store = StateStore(tmp_path / "state.db")
    parent = root(store)
    child = store.create_subtask(parent.task_id, request(), execution=CONFIG.resolve_execution("subtask"))
    if terminal == "completed":
        finish(store, child)
    elif terminal == "failed":
        store.mark_task_failed(child.task_id, "failed")
    else:
        store.cancel_task_tree(child.task_id)
    restarted = StateStore(store.db_path)
    assert restarted.task_status(child.task_id) == terminal
    assert restarted.context_scope(child.context_key).lifecycle == "closing"
    assert restarted.context_scope(parent.context_key).lifecycle == "active"
    assert [scope.context_key for scope in restarted.closing_contexts()] == [child.context_key]


def test_concurrent_retries_create_one_child_and_preserve_input(tmp_path):
    store = StateStore(tmp_path / "state.db")
    parent = root(store)
    with ThreadPoolExecutor(max_workers=4) as workers:
        children = list(
            workers.map(
                lambda _: store.create_subtask(
                    parent.task_id, request(), execution=CONFIG.resolve_execution("subtask")
                ),
                range(8),
            )
        )
    assert len({child.task_id for child in children}) == 1
    child = children[0]
    assert child.spawned_by_task_id == parent.task_id
    assert child.developer_instructions == "Fresh input"
    assert child.prompt == "Design from the requirements"
    assert store.root_task_id(child.task_id) == parent.task_id
    assert store.context_scope(child.context_key).parent_context_key == parent.context_key
    with pytest.raises(ValueError, match="different input"):
        store.create_subtask(
            parent.task_id,
            request().model_copy(update={"prompt": "Changed requirements"}),
            execution=CONFIG.resolve_execution("subtask"),
        )


@pytest.mark.parametrize("legacy", [False, True])
def test_request_keys_survive_restart_and_legacy_schema_is_rejected(tmp_path, legacy):
    path = tmp_path / "state.db"
    store = StateStore(path)
    first = root(store)
    child = store.create_subtask(first.task_id, request(), execution=CONFIG.resolve_execution("subtask"))
    if legacy:
        with sqlite3.connect(path) as conn:
            conn.executescript("""
                ALTER TABLE subtask_requests RENAME TO current_requests;
                CREATE TABLE subtask_requests (
                    parent_context_key TEXT NOT NULL, parent_generation INTEGER NOT NULL,
                    request_key TEXT NOT NULL, request_json TEXT NOT NULL, task_id TEXT NOT NULL UNIQUE,
                    PRIMARY KEY (parent_context_key, parent_generation, request_key)
                );
                INSERT INTO subtask_requests
                    SELECT p.context_key,p.context_generation,s.request_key,s.request_json,s.task_id
                    FROM current_requests s JOIN task_runs p ON p.task_id=s.parent_task_id;
                DROP TABLE current_requests;
                PRAGMA user_version=0;
            """)
    if legacy:
        with pytest.raises(ValueError, match="Unsupported state schema version"):
            StateStore(path)
        return
    store = StateStore(path)
    assert store.create_subtask(first.task_id, request(), execution=CONFIG.resolve_execution("subtask")) == child
    finish(store, child)
    finish(store, first)
    second = root(store, "followup")
    assert second.context_generation == first.context_generation
    next_child = store.create_subtask(second.task_id, request(), execution=CONFIG.resolve_execution("subtask"))
    assert next_child.task_id != child.task_id
    assert next_child.spawned_by_task_id == second.task_id
    store.wait_for_subtasks(second.task_id, [next_child.task_id])
    assert not store.wait_is_ready(second.task_id)


def test_concurrent_preparations_deduplicate_original_input(tmp_path):
    store = StateStore(tmp_path / "state.db")
    parent = root(store)
    original = request()
    with ThreadPoolExecutor(max_workers=4) as workers:
        children = list(
            workers.map(
                lambda i: store.create_subtask(
                    parent.task_id,
                    original,
                    prepared=original.model_copy(update={"inputs": {"target": i}}),
                    execution=CONFIG.resolve_execution("subtask"),
                ),
                range(8),
            )
        )
    assert len({child.task_id for child in children}) == 1
    reopened = StateStore(store.db_path)
    assert reopened.existing_subtask(parent.task_id, original) == children[0]
    assert len(reopened.subtasks(parent.task_id)) == 1


@pytest.mark.parametrize("finish_before_wait", [False, True])
def test_wait_survives_restart_and_observes_child_finishing_on_either_side(tmp_path, finish_before_wait):
    path = tmp_path / "state.db"
    store = StateStore(path)
    parent = root(store)
    child = store.create_subtask(parent.task_id, request(), execution=CONFIG.resolve_execution("subtask"))
    if finish_before_wait:
        finish(store, child)
    store.wait_for_subtasks(parent.task_id, [child.task_id])
    store.mark_task_waiting(parent.task_id)
    resumed = StateStore(path)
    assert resumed.wait_is_ready(parent.task_id) is finish_before_wait
    if not finish_before_wait:
        finish(resumed, child)
    assert resumed.wait_is_ready(parent.task_id)
    assert [task.task_id for task in resumed.unfinished_roots()] == [parent.task_id]
    assert resumed.resume_subtasks(parent.task_id)[0].task_id == child.task_id
    assert resumed.task_status(parent.task_id) == "queued"
    assert resumed.waiting_for(parent.task_id) == []
    assert resumed.resume_subtasks(parent.task_id) == []


def test_cannot_wait_on_other_roots_or_an_ancestor(tmp_path):
    store = StateStore(tmp_path / "state.db")
    parent = root(store)
    child = store.create_subtask(parent.task_id, request(), execution=CONFIG.resolve_execution("subtask"))
    store.mark_task_running(child.task_id, None)
    unrelated = AgentTask(
        task_id="other", context_key="pr:2", action=TaskAction.RUN, prompt="Other", execution=CONFIG.resolve_execution()
    )
    store.record_task(unrelated)
    with pytest.raises(ValueError, match="descendant"):
        store.wait_for_subtasks(child.task_id, [parent.task_id])
    with pytest.raises(ValueError, match="descendant"):
        store.wait_for_subtasks(parent.task_id, [unrelated.task_id])


@pytest.mark.parametrize("mode", ["any", "all"])
@pytest.mark.parametrize("terminal", ["completed", "failed", "cancelled"])
def test_wait_mode_and_unconsumed_results_survive_restart(tmp_path, mode, terminal):
    path = tmp_path / "state.db"
    store = StateStore(path)
    parent = root(store)
    first, second = [
        store.create_subtask(parent.task_id, request(key), execution=CONFIG.resolve_execution("subtask"))
        for key in ("first", "second")
    ]
    store.wait_for_subtasks(parent.task_id, [first.task_id, second.task_id], mode)
    if terminal == "failed":
        store.mark_task_failed(first.task_id, "investigation failed")
    elif terminal == "cancelled":
        store.cancel_task_tree(first.task_id)
    else:
        finish(store, first)
    store = StateStore(path)
    assert store.wait_is_ready(parent.task_id) is (mode == "any")
    if mode == "all":
        with pytest.raises(ValueError, match="not finished"):
            store.resume_subtasks(parent.task_id)
        finish(store, second)
    delivered = tuple(child.task_id for child in store.resume_subtasks(parent.task_id))
    assert set(delivered) == ({first.task_id} if mode == "any" else {first.task_id, second.task_id})
    store = StateStore(path)
    assert set(store.pending_subtask_deliveries(parent.task_id)) == set(delivered)
    # Merely starting (or interrupting) the consuming turn cannot acknowledge evidence.
    store.mark_task_running(parent.task_id, None)
    store.mark_task_interrupted(parent.task_id, "restart")
    assert set(StateStore(path).pending_subtask_deliveries(parent.task_id)) == set(delivered)
    store.mark_task_done(
        TaskRunResult(
            task_id=parent.task_id, status=TaskStatus.WAITING, thread_id=None, turn_id=None, final_message="wait"
        ),
        consumed_subtasks=delivered,
    )
    assert StateStore(path).pending_subtask_deliveries(parent.task_id) == []
    assert set(store.unconsumed_subtasks(parent.task_id)) == ({second.task_id} if mode == "any" else set())


def test_v4_upgrade_preserves_wait_and_pending_continuation(tmp_path):
    path = tmp_path / "state.db"
    store = StateStore(path)
    parent = root(store)
    child = store.create_subtask(parent.task_id, request(), execution=CONFIG.resolve_execution("subtask"))
    finish(store, child)
    store.wait_for_subtasks(parent.task_id, [child.task_id])
    store.update_task_input(parent.model_copy(update={"metadata": {"resumed_subtasks": [child.task_id]}}))
    with sqlite3.connect(path) as conn:
        revert_to_v6(conn)
        conn.execute("ALTER TABLE task_runs DROP COLUMN retry_count")
        conn.execute("ALTER TABLE task_runs DROP COLUMN retry_at")
        conn.execute("ALTER TABLE task_runs DROP COLUMN wait_mode")
        conn.execute("DROP TABLE subtask_deliveries")
        conn.execute("PRAGMA user_version=4")
    store = StateStore(path)
    assert store.wait_is_ready(parent.task_id)
    assert store.pending_subtask_deliveries(parent.task_id) == [child.task_id]
    assert "resumed_subtasks" not in store.task_request(parent.task_id).metadata


def test_receipt_and_successful_turn_commit_atomically(tmp_path):
    store = StateStore(tmp_path / "state.db")
    parent = root(store)
    child = store.create_subtask(parent.task_id, request(), execution=CONFIG.resolve_execution("subtask"))
    finish(store, child)
    store.wait_for_subtasks(parent.task_id, [child.task_id])
    store.resume_subtasks(parent.task_id)
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("""CREATE TRIGGER reject_receipt BEFORE UPDATE ON subtask_deliveries
            BEGIN SELECT RAISE(ABORT, 'receipt failed'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="receipt failed"):
        store.mark_task_done(
            TaskRunResult(
                task_id=parent.task_id, status=TaskStatus.COMPLETED, thread_id=None, turn_id=None, final_message="done"
            ),
            consumed_subtasks=(child.task_id,),
        )
    assert store.task_status(parent.task_id) == "queued"
    assert store.pending_subtask_deliveries(parent.task_id) == [child.task_id]


def test_closing_tree_rejects_creation_and_recovery_and_reopen_fences_old_results(tmp_path):
    store = StateStore(tmp_path / "state.db")
    parent = root(store)
    child = store.create_subtask(parent.task_id, request(), execution=CONFIG.resolve_execution("subtask"))
    store.mark_task_running(child.task_id, None)
    grandchild = store.create_subtask(child.task_id, request("test"), execution=CONFIG.resolve_execution("subtask"))
    scopes = store.begin_context_cleanup(parent.context_key)
    assert {scope.context_key for scope in scopes} == {parent.context_key, child.context_key, grandchild.context_key}
    with pytest.raises(ValueError, match="closing"):
        store.create_subtask(child.task_id, request("late"), execution=CONFIG.resolve_execution("subtask"))
    assert store.unfinished_roots() == []
    for scope in reversed(scopes):
        store.close_context_scope(scope.context_key, scope.generation)
    reopened = root(store, "reopened")
    assert reopened.context_generation == parent.context_generation + 1
    assert store.task_is_active(child.task_id) is False
    with pytest.raises(ValueError, match="inactive"):
        store.record_subtask_result(child.task_id, {"summary": "late", "artifacts": []})
    finish(store, child)
    assert store.task_status(child.task_id) == "cancelled"
    store.close_context_scope(parent.context_key, parent.context_generation)
    assert store.context_scope(parent.context_key).lifecycle == "active"


def test_creation_racing_cleanup_never_leaves_an_active_orphan(tmp_path):
    store = StateStore(tmp_path / "state.db")
    parent = root(store)
    with ThreadPoolExecutor(max_workers=2) as workers:
        creation = workers.submit(
            store.create_subtask, parent.task_id, request(), execution=CONFIG.resolve_execution("subtask")
        )
        cleanup = workers.submit(store.begin_context_cleanup, parent.context_key)
        cleanup.result()
        try:
            child = creation.result()
        except ValueError:
            pass
        else:
            assert store.context_scope(child.context_key).lifecycle == "closing"
            assert store.task_is_active(child.task_id) is False


def test_reloaded_subtasks_remain_separate_from_coalesced_events(tmp_path):
    store = StateStore(tmp_path / "state.db")
    parent = root(store)
    child = store.create_subtask(parent.task_id, request(), execution=CONFIG.resolve_execution("subtask"))
    reloaded = StateStore(tmp_path / "state.db")
    assert reloaded.task_request(parent.task_id).spawned_by_task_id is None
    assert [item.task_id for item in reloaded.subtasks(parent.task_id)] == [child.task_id]
    assert reloaded.coalesced_tasks_for(parent.task_id) == []


@pytest.mark.parametrize("failed_owner", ["root", "child"])
def test_failure_and_descendant_cancellation_commit_or_rollback_together(tmp_path, failed_owner):
    path = tmp_path / "state.db"
    store = StateStore(path)
    parent = root(store)
    child = store.create_subtask(parent.task_id, request(), execution=CONFIG.resolve_execution("subtask"))
    store.mark_task_running(child.task_id, None)
    pending = store.create_subtask(child.task_id, request("pending"), execution=CONFIG.resolve_execution("subtask"))
    completed = store.create_subtask(child.task_id, request("completed"), execution=CONFIG.resolve_execution("subtask"))
    finish(store, completed)
    sibling = store.create_subtask(parent.task_id, request("sibling"), execution=CONFIG.resolve_execution("subtask"))
    owner = parent if failed_owner == "root" else child
    # Failure halfway through persistence must not leave a terminal owner behind.
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TRIGGER reject_cancel BEFORE UPDATE OF status ON task_runs
            WHEN NEW.status = 'cancelled'
            BEGIN SELECT RAISE(ABORT, 'interrupted cancellation'); END;
        """)
    with pytest.raises(sqlite3.IntegrityError, match="interrupted cancellation"):
        store.mark_task_failed(owner.task_id, "backend failed")
    reloaded = StateStore(path)
    assert reloaded.task_status(owner.task_id) == "running"
    assert reloaded.task_status(pending.task_id) == "queued"
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TRIGGER reject_cancel")
    reloaded.mark_task_failed(owner.task_id, "backend failed")
    reloaded = StateStore(path)
    assert reloaded.task_status(owner.task_id) == "failed"
    assert reloaded.task_status(pending.task_id) == "cancelled"
    assert reloaded.task_status(completed.task_id) == "completed"
    assert reloaded.task_status(sibling.task_id) == ("cancelled" if failed_owner == "root" else "queued")
    assert {task.task_id for task in reloaded.unfinished_tasks()} == (
        set() if failed_owner == "root" else {parent.task_id, sibling.task_id}
    )


def test_child_workspace_and_wait_roundtrip_preserve_pinned_revision(tmp_path):
    store = StateStore(tmp_path / "state.db")
    parent = AgentTask(
        task_id="root",
        context_key="pr:1",
        action=TaskAction.RUN,
        prompt="Review",
        workspace=WorkspaceRef(key="repo", local_path=tmp_path, revision="head"),
        execution=CONFIG.resolve_execution(),
    )
    store.record_task(parent)
    store.mark_task_running(parent.task_id, None)
    spec = request().model_copy(update={"revision": "base"})
    child = store.create_subtask(parent.task_id, spec, execution=CONFIG.resolve_execution("subtask"))
    assert store.create_subtask(parent.task_id, spec, execution=CONFIG.resolve_execution("subtask")) == child
    assert child.workspace is not None
    assert child.workspace.local_path == tmp_path
    assert child.workspace.revision == "base"
    finish(store, child)
    store.wait_for_subtasks(parent.task_id, [child.task_id])
    store.resume_subtasks(parent.task_id)
    assert store.task_request(parent.task_id).workspace == parent.workspace


def test_old_cleanup_does_not_close_reopened_context(tmp_path):
    store = StateStore(tmp_path / "state.db")
    original = root(store)
    store.begin_context_cleanup(original.context_key, original.context_generation)
    store.close_context_scope(original.context_key, original.context_generation)
    reopened = root(store, "reopened")
    assert store.begin_context_cleanup(original.context_key, original.context_generation) == []
    assert store.task_is_active(reopened.task_id)


def test_ignored_event_after_cleanup_finishes_without_reopening_context(tmp_path):
    store = StateStore(tmp_path / "state.db")
    original = root(store)
    store.begin_context_cleanup(original.context_key)
    store.close_context_scope(original.context_key, original.context_generation)
    ignored = original.model_copy(update={"task_id": "ignored", "action": TaskAction.IGNORED})
    store.record_task(ignored)
    finish(store, ignored)
    assert store.task_status(ignored.task_id) == "completed"
    assert store.context_scope(original.context_key).lifecycle == "closed"
    assert store.unfinished_tasks() == []
