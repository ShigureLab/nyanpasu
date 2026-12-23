from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from nyanpasu_memory.store import MemoryAccess

from nyanpasu.models import (
    AgentContext,
    AgentTask,
    CoalescedTaskRecord,
    ContextLease,
    ContextScope,
    DashboardPluginSummary,
    DashboardSnapshot,
    DashboardTaskItem,
    DashboardTotals,
    PersistentSubtask,
    SubtaskFollowup,
    SubtaskRequest,
    TaskAction,
    TaskRunResult,
    TaskRunSummary,
    TaskStatus,
    json_dumps,
)
from nyanpasu.presentation import task_title
from nyanpasu.schema import initialize

if TYPE_CHECKING:
    from nyanpasu.targets import ExecutionTarget

# A coalesced task is executed by its parent; do not maintain a second backend binding.
TASK_RUNS = """
    SELECT r.task_id, r.dedupe_key, r.context_key, r.action, r.status, r.event_worktree,
           r.thread_id, r.turn_id, r.task_json, r.coalesced_into, r.error, r.created_at, r.updated_at,
           r.spawned_by_task_id, r.context_generation, r.retry_count, r.retry_at,
           coalesce(parent.backend, r.backend) AS backend
    FROM task_runs r LEFT JOIN task_runs parent ON parent.task_id=r.coalesced_into
"""

# A continued child can refer to workers from its own earlier rounds. Root jobs
# sharing a PR context do not inherit each other's children.
SUBTASK_OWNER_ROUNDS = """
    WITH RECURSIVE rounds(task_id, previous_id) AS (
        SELECT task_id, CASE WHEN spawned_by_task_id IS NOT NULL THEN json_extract(task_json, '$.metadata.followup_of') END
        FROM task_runs WHERE task_id=?
        UNION ALL SELECT r.task_id, json_extract(r.task_json, '$.metadata.followup_of')
        FROM task_runs r JOIN rounds ON r.task_id=rounds.previous_id
    ) SELECT task_id FROM rounds
"""


class StateStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            initialize(conn)

    def record_task(self, task: AgentTask) -> bool:
        accepted, _ = self.enqueue_task(task)
        return accepted

    def enqueue_task(self, task: AgentTask, *, coalesce_since: float | None = None) -> tuple[bool, str | None]:
        """Record and optionally merge a task before another worker can claim either task."""
        if task.execution is None:
            raise ValueError("task execution must be resolved before admission")
        execution = task.execution
        now = time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute(
                "SELECT 1 FROM task_runs WHERE task_id=? OR dedupe_key=?", (task.task_id, task.dedupe_key)
            ).fetchone():
                return False, None
            scope = self._ensure_scope(conn, task.context_key, reopen=task.action is TaskAction.RUN)
            if scope.lifecycle == "closing" and task.action is TaskAction.RUN:
                raise ValueError("context is closing")
            if task.spawned_by_task_id is not None:
                raise ValueError("child tasks must be created through create_subtask")
            task = task.model_copy(update={"context_generation": scope.generation})
            backend = execution.backend
            if task.action is TaskAction.CLEANUP:
                context = conn.execute(
                    "SELECT backend FROM agent_contexts WHERE context_key=?", (task.context_key,)
                ).fetchone()
                if context is not None:
                    backend = context["backend"]
            try:
                conn.execute(
                    """
                    INSERT INTO task_runs (
                        task_id, dedupe_key, context_key, action, status, task_json, created_at, updated_at, backend,
                        context_generation
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        task.task_id,
                        task.dedupe_key,
                        task.context_key,
                        task.action.value,
                        TaskStatus.QUEUED.value,
                        json_dumps(_task_to_json(task)),
                        now,
                        now,
                        backend,
                        scope.generation,
                    ),
                )
            except sqlite3.IntegrityError:
                return False, None
            if coalesce_since is None or not task.coalesce_key or task.action is not TaskAction.RUN:
                return True, None
            row = conn.execute(
                """
                SELECT task_id, action, task_json, created_at, backend FROM task_runs
                WHERE context_key = ? AND status = ? AND task_id <> ? AND thread_id IS NULL
                ORDER BY created_at DESC LIMIT 1
                """,
                (task.context_key, TaskStatus.QUEUED.value, task.task_id),
            ).fetchone()
            if (
                row is None
                or row["action"] != TaskAction.RUN.value
                or (not task.coalesce_until_started and row["created_at"] < coalesce_since)
                or row["backend"] != backend
            ):
                return True, None
            queued = AgentTask.model_validate(json.loads(row["task_json"]))
            assert queued.execution is not None
            if (
                queued.kind != task.kind
                or queued.execution.model_dump(exclude={"sources"}) != execution.model_dump(exclude={"sources"})
                or queued.memory != task.memory
            ):
                return True, None
            if queued.coalesce_key != task.coalesce_key or queued.metadata.get("plugin_id") != task.metadata.get(
                "plugin_id"
            ):
                return True, None
            conn.execute(
                "UPDATE task_runs SET status = ?, coalesced_into = ?, updated_at = ? WHERE task_id = ?",
                (
                    TaskStatus.COMPLETED.value,
                    queued.task_id,
                    now,
                    task.task_id,
                ),
            )
            return True, queued.task_id

    def queued_followup(self, target: AgentTask) -> tuple[AgentTask, ...]:
        with self._connect() as conn:
            rows = conn.execute(
                """WITH next AS (
                    SELECT task_id, thread_id, retry_count, task_json FROM task_runs
                    WHERE context_key=? AND context_generation=? AND status='queued'
                      AND created_at > (SELECT created_at FROM task_runs WHERE task_id=?)
                    ORDER BY created_at LIMIT 1
                )
                SELECT r.task_json FROM next n JOIN task_runs r
                    ON r.task_id=n.task_id OR r.coalesced_into=n.task_id
                WHERE n.thread_id IS NULL AND n.retry_count=0
                  AND json_type(n.task_json, '$.metadata.coalesced_task_ids') IS NULL
                ORDER BY r.task_id<>n.task_id, r.created_at""",
                (target.context_key, target.context_generation, target.task_id),
            ).fetchall()
        return tuple(AgentTask.model_validate_json(row["task_json"]) for row in rows)

    def mark_task_steered(self, task_id: str, target_id: str, batch_size: int) -> bool:
        with self._connect() as conn:
            # Another service can append to the queued batch while the backend acknowledges it.
            # Keep that batch runnable if it now includes an undelivered event.
            updated = conn.execute(
                """UPDATE task_runs SET status='completed', coalesced_into=?, updated_at=?
                WHERE (task_id=? OR coalesced_into=?)
                  AND EXISTS (SELECT 1 FROM task_runs WHERE task_id=? AND status='queued')
                  AND (SELECT count(*) FROM task_runs WHERE coalesced_into=?)=?""",
                (target_id, time.time(), task_id, task_id, task_id, task_id, batch_size - 1),
            )
            return updated.rowcount == batch_size

    def mark_task_running(self, task_id: str, event_worktree: Path | None, backend: str | None = None) -> None:
        self._update_task(task_id, TaskStatus.RUNNING, event_worktree=event_worktree, backend=backend)

    def bind_task_event_worktree(self, task_id: str, path: Path) -> None:
        # Creation may finish during cancellation; record ownership without reviving the task.
        with self._connect() as conn:
            conn.execute(
                """UPDATE task_runs SET event_worktree=?,updated_at=? WHERE task_id=? AND EXISTS (
                    SELECT 1 FROM context_scopes c WHERE c.context_key=task_runs.context_key
                    AND c.generation=task_runs.context_generation AND c.lifecycle <> 'closed'
                )""",
                (str(path), time.time(), task_id),
            )

    @staticmethod
    def _ensure_scope(conn: sqlite3.Connection, key: str, *, reopen: bool = False) -> ContextScope:
        conn.execute("INSERT OR IGNORE INTO context_scopes (context_key,generation) VALUES (?,1)", (key,))
        row = conn.execute("SELECT * FROM context_scopes WHERE context_key=?", (key,)).fetchone()
        scope = ContextScope.model_validate(dict(row))
        if reopen and scope.lifecycle == "closed":
            conn.execute(
                "UPDATE context_scopes SET generation=generation+1,lifecycle='active' WHERE context_key=?", (key,)
            )
            scope = scope.model_copy(update={"generation": scope.generation + 1, "lifecycle": "active"})
        return scope

    def context_scope(self, key: str) -> ContextScope:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM context_scopes WHERE context_key=?", (key,)).fetchone()
        if row is None:
            raise ValueError("unknown context")
        return ContextScope.model_validate(dict(row))

    @staticmethod
    def _active_task(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row:
        row = conn.execute(
            """SELECT r.* FROM task_runs r JOIN context_scopes c USING(context_key)
            WHERE r.task_id=? AND r.context_generation=c.generation AND c.lifecycle='active'
            AND r.status IN ('queued','running','waiting')""",
            (task_id,),
        ).fetchone()
        if row is None:
            raise ValueError("task is inactive or its context is closing")
        return row

    def task_is_active(self, task_id: str) -> bool:
        with self._connect() as conn:
            try:
                self._active_task(conn, task_id)
            except ValueError:
                return False
        return True

    def existing_subtask(self, parent_id: str, request: SubtaskRequest | SubtaskFollowup) -> AgentTask | None:
        with self._connect() as conn:
            self._active_task(conn, parent_id)
            return self._existing_subtask(conn, parent_id, request)

    @staticmethod
    def _existing_subtask(
        conn: sqlite3.Connection, parent_id: str, request: SubtaskRequest | SubtaskFollowup
    ) -> AgentTask | None:
        previous = conn.execute(
            """SELECT r.task_json,s.request_json FROM subtask_requests s
            JOIN task_runs r ON r.task_id=s.task_id WHERE s.parent_task_id=? AND s.request_key=?""",
            (parent_id, request.request_key),
        ).fetchone()
        if previous is None:
            return None
        saved = json.loads(previous["request_json"])
        model = SubtaskFollowup if "task_id" in saved else SubtaskRequest
        if model.model_validate(saved) != request:
            raise ValueError("subtask request key was used with different input")
        return AgentTask.model_validate(json.loads(previous["task_json"]))

    def create_subtask(
        self,
        parent_id: str,
        request: SubtaskRequest,
        *,
        execution: ExecutionTarget,
        prepared: SubtaskRequest | None = None,
    ) -> AgentTask:
        """Create ownership and execution together; retries cannot leave an orphan."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            parent = self._active_task(conn, parent_id)
            if previous := self._existing_subtask(conn, parent_id, request):
                return previous
            if parent["status"] != "running":
                raise ValueError("only a running task may create a subtask")
            original = AgentTask.model_validate(json.loads(parent["task_json"]))
            original_request = request
            request = prepared or request
            inputs = dict(request.inputs)
            query = inputs.pop("memory_query", None) if prepared else None
            workspace = original.workspace
            if request.revision is not None:
                if workspace is None:
                    raise ValueError("a revision requires a repository workspace")
                workspace = workspace.model_copy(update={"revision": request.revision, "ref": None})
            if request.workspace_mode == "snapshot" and (workspace is None or not workspace.revision):
                raise ValueError("a snapshot requires a pinned repository revision")
            task_id = str(uuid4())
            child = AgentTask(
                task_id=task_id,
                action=TaskAction.RUN,
                context_key=f"{original.context_key}/subtask/{task_id}",
                prompt=request.prompt,
                kind=request.kind,
                execution_override=request.execution,
                execution=execution,
                memory=MemoryAccess(original.memory.read_domains if request.memory_enabled else ()),
                developer_instructions=request.developer_instructions,
                workspace=workspace,
                workspace_mode=request.workspace_mode,
                spawned_by_task_id=parent_id,
                metadata={
                    "purpose": request.purpose,
                    "inputs": inputs,
                    **({"memory_query": query} if query is not None else {}),
                    "request": {"title": request.purpose},
                    "source_plugin_id": original.metadata.get("plugin_id", original.metadata.get("source_plugin_id")),
                },
            )
            source = None
            if isinstance(prepared, PersistentSubtask):
                source = self._role_session(conn, parent, child, prepared)
            return self._insert_subtask(conn, parent, child, original_request, source)

    @staticmethod
    def _role_session(
        conn: sqlite3.Connection, parent: sqlite3.Row, child: AgentTask, prepared: PersistentSubtask
    ) -> sqlite3.Row | None:
        """Find the last assignment, including nested workers, in this root context's lifetime."""
        root = StateStore._root_task(conn, parent["task_id"])
        field = prepared.identity_input
        # Keep the small tree on the outer side of the join. Otherwise SQLite
        # can scan and decode every subtask in the database while holding the write lock.
        source = conn.execute(
            """WITH RECURSIVE tree(task_id,root_id) AS (
                SELECT task_id,task_id FROM task_runs
                WHERE context_key=? AND context_generation=? AND spawned_by_task_id IS NULL
                UNION ALL SELECT t.task_id,tree.root_id FROM tree JOIN task_runs t ON t.spawned_by_task_id=tree.task_id
            )
            SELECT t.*,tree.root_id,c.lifecycle FROM tree CROSS JOIN task_runs t USING(task_id)
            JOIN context_scopes c ON c.context_key=t.context_key AND c.generation=t.context_generation
            WHERE t.spawned_by_task_id IS NOT NULL AND json_extract(t.task_json,'$.metadata.purpose')=?
              AND json_extract(t.task_json,?) IS ?
            ORDER BY t.created_at DESC,t.rowid DESC LIMIT 1""",
            (
                root["context_key"],
                root["context_generation"],
                prepared.purpose,
                f"$.metadata.inputs.{field}" if field else None,
                prepared.inputs[field] if field else None,
            ),
        ).fetchone()
        if (
            source is None
            or source["root_id"] == root["task_id"]
            or source["status"] != "completed"
            or source["lifecycle"] != "closed"
            or not source["thread_id"]
        ):
            return None
        previous = AgentTask.model_validate_json(source["task_json"])
        assert previous.execution is not None and child.execution is not None
        if (
            previous.metadata.get("source_plugin_id") != child.metadata["source_plugin_id"]
            or previous.kind != child.kind
            or previous.memory != child.memory
            or previous.workspace_mode != child.workspace_mode
            or (previous.workspace.key if previous.workspace else None)
            != (child.workspace.key if child.workspace else None)
            or source["backend"] != child.execution.backend
            or previous.execution.driver != child.execution.driver
        ):
            return None
        return source

    @staticmethod
    def _insert_subtask(
        conn: sqlite3.Connection,
        parent: sqlite3.Row,
        child: AgentTask,
        request: SubtaskRequest | SubtaskFollowup,
        source: sqlite3.Row | None,
    ) -> AgentTask:
        if source is None:
            conn.execute(
                """INSERT INTO context_scopes
                (context_key,generation,parent_context_key,parent_generation) VALUES (?,1,?,?)""",
                (child.context_key, parent["context_key"], parent["context_generation"]),
            )
        else:
            # Only the conversation crosses assignments. Rebind cleanup to the current owner.
            child = child.model_copy(
                update={
                    "context_key": source["context_key"],
                    "context_generation": source["context_generation"] + 1,
                }
            )
            conn.execute(
                """UPDATE context_scopes SET lifecycle='active',generation=?,parent_context_key=?,parent_generation=?
                WHERE context_key=?""",
                (child.context_generation, parent["context_key"], parent["context_generation"], child.context_key),
            )
        assert child.execution is not None
        now = time.time()
        conn.execute(
            """INSERT INTO task_runs
            (task_id,context_key,action,status,task_json,created_at,updated_at,backend,spawned_by_task_id,
             context_generation,thread_id) VALUES (?,?,?,'queued',?,?,?,?,?,?,?)""",
            (
                child.task_id,
                child.context_key,
                child.action.value,
                child.model_dump_json(),
                now,
                now,
                child.execution.backend,
                child.spawned_by_task_id,
                child.context_generation,
                source["thread_id"] if source else None,
            ),
        )
        conn.execute(
            "INSERT INTO subtask_requests VALUES (?,?,?,?)",
            (child.spawned_by_task_id, request.request_key, request.model_dump_json(), child.task_id),
        )
        return child

    @staticmethod
    def _latest_child_round(conn: sqlite3.Connection, parent_id: str, target: str) -> sqlite3.Row:
        row = conn.execute(
            f"""WITH owners AS ({SUBTASK_OWNER_ROUNDS})
            SELECT r.*, c.lifecycle FROM task_runs target JOIN context_scopes c USING(context_key)
            JOIN task_runs r ON r.context_key=c.context_key AND r.context_generation=c.generation
            WHERE target.task_id=? AND target.spawned_by_task_id IN owners
            AND r.spawned_by_task_id IN owners AND r.action='run'""",
            (parent_id, target),
        ).fetchone()
        if row is None:
            raise ValueError("followup requires a direct child of this parent task")
        return row

    def latest_child_round(self, parent_id: str, target: str) -> TaskRunSummary:
        with self._connect() as conn:
            return _task_summary_from_row(self._latest_child_round(conn, parent_id, target))

    def followup_subtask(self, parent_id: str, request: SubtaskFollowup, *, execution: ExecutionTarget) -> AgentTask:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            parent = self._active_task(conn, parent_id)
            if previous := self._existing_subtask(conn, parent_id, request):
                return previous
            if parent["status"] != "running":
                raise ValueError("only a running parent may follow up")
            source = self._latest_child_round(conn, parent_id, request.task_id)
            if source["status"] in {"queued", "running", "waiting"}:
                raise ValueError("child is still active; await its current run before following up")
            if source["lifecycle"] != "closed":
                raise ValueError("child workspace cleanup has not finished")
            if not source["thread_id"]:
                raise ValueError("child has no saved native session to continue")
            previous = AgentTask.model_validate_json(source["task_json"])
            assert previous.execution is not None
            if execution.backend != source["backend"] or execution.driver != previous.execution.driver:
                raise ValueError("the configured backend has changed; create a new child to use the new backend")
            if previous.workspace is not None and not previous.workspace.revision:
                raise ValueError("child has no recorded repository revision to restore")
            child = previous.model_copy(
                update={
                    "task_id": str(uuid4()),
                    "prompt": request.message,
                    "execution": execution,
                    "spawned_by_task_id": parent_id,
                    "metadata": {**previous.metadata, "followup_of": source["task_id"]},
                }
            )
            return self._insert_subtask(conn, parent, child, request, source)

    def root_task_id(self, task_id: str) -> str:
        with self._connect() as conn:
            return self._root_task(conn, task_id)["task_id"]

    @staticmethod
    def _root_task(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row:
        while True:
            row = conn.execute(
                "SELECT task_id,spawned_by_task_id,context_key,context_generation FROM task_runs WHERE task_id=?",
                (task_id,),
            ).fetchone()
            if row is None:
                raise ValueError("unknown task")
            if row["spawned_by_task_id"] is None:
                return row
            task_id = row["spawned_by_task_id"]

    @staticmethod
    def _descendants(conn: sqlite3.Connection, task_id: str, previous_rounds: bool = False) -> list[sqlite3.Row]:
        owners = SUBTASK_OWNER_ROUNDS if previous_rounds else "SELECT ?"
        return conn.execute(
            f"""WITH RECURSIVE children AS (
            SELECT * FROM task_runs WHERE spawned_by_task_id IN ({owners})
            UNION ALL SELECT r.* FROM task_runs r JOIN children c ON r.spawned_by_task_id=c.task_id
        ) SELECT * FROM children ORDER BY created_at,task_id""",
            (task_id,),
        ).fetchall()

    def subtasks(self, task_id: str, previous_rounds: bool = False) -> list[TaskRunSummary]:
        with self._connect() as conn:
            return [_task_summary_from_row(row) for row in self._descendants(conn, task_id, previous_rounds)]

    def unfinished_roots(self) -> list[AgentTask]:
        return [
            task
            for task in self.unfinished_tasks()
            if task.spawned_by_task_id is None and self.task_is_active(task.task_id)
        ]

    def wait_for_subtasks(self, task_id: str, children: list[str], mode: str = "all") -> None:
        if not children or len(children) != len(set(children)):
            raise ValueError("specify distinct descendant task IDs")
        if mode not in {"any", "all"}:
            raise ValueError("wait mode must be any or all")
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._active_task(conn, task_id)
            descendants = {row["task_id"] for row in self._descendants(conn, task_id)}
            if not set(children) <= descendants:
                raise ValueError("may only wait for descendant tasks")
            conn.execute(
                "UPDATE task_runs SET wait_for=?,wait_mode=? WHERE task_id=?", (json_dumps(children), mode, task_id)
            )

    def waiting_for(self, task_id: str) -> list[str]:
        with self._connect() as conn:
            row = conn.execute("SELECT wait_for FROM task_runs WHERE task_id=?", (task_id,)).fetchone()
        return json.loads(row["wait_for"]) if row and row["wait_for"] else []

    def wait_is_ready(self, task_id: str) -> bool:
        with self._connect() as conn:
            parent = conn.execute("SELECT * FROM task_runs WHERE task_id=?", (task_id,)).fetchone()
            rows = self._wait_results(conn, parent)
        return rows is not None

    @staticmethod
    def _wait_results(conn: sqlite3.Connection, parent: sqlite3.Row) -> list[sqlite3.Row] | None:
        children = json.loads(parent["wait_for"]) if parent["wait_for"] else []
        rows = [conn.execute("SELECT * FROM task_runs WHERE task_id=?", (child,)).fetchone() for child in children]
        ready = [row for row in rows if row["status"] in {"completed", "failed", "cancelled"}]
        return ready if not children or len(ready) == len(rows) or (parent["wait_mode"] == "any" and ready) else None

    def mark_task_waiting(self, task_id: str) -> None:
        self._update_task(task_id, TaskStatus.WAITING)

    def resume_subtasks(self, task_id: str) -> list[TaskRunSummary]:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            parent = self._active_task(conn, task_id)
            children = json.loads(parent["wait_for"]) if parent["wait_for"] else []
            if not children:
                return []
            rows = self._wait_results(conn, parent)
            if rows is None:
                raise ValueError("subtasks are not finished")
            conn.executemany(
                """INSERT INTO subtask_deliveries (parent_task_id,child_task_id) VALUES (?,?)
                ON CONFLICT(parent_task_id,child_task_id) DO UPDATE SET consumed_at=NULL""",
                [(task_id, row["task_id"]) for row in rows],
            )
            conn.execute(
                """UPDATE task_runs SET wait_for=NULL,status='queued',updated_at=?
                WHERE task_id=?""",
                (time.time(), task_id),
            )
        return [_task_summary_from_row(row) for row in rows]

    def pending_subtask_deliveries(self, task_id: str) -> list[str]:
        with self._connect() as conn:
            return [
                row[0]
                for row in conn.execute(
                    """SELECT child_task_id FROM subtask_deliveries
                WHERE parent_task_id=? AND consumed_at IS NULL ORDER BY child_task_id""",
                    (task_id,),
                )
            ]

    def unconsumed_subtasks(self, task_id: str) -> list[str]:
        """Direct children still running or whose terminal result has not been consumed."""
        with self._connect() as conn:
            return [
                row[0]
                for row in conn.execute(
                    """SELECT r.task_id FROM task_runs r LEFT JOIN subtask_deliveries d
                ON d.parent_task_id=? AND d.child_task_id=r.task_id
                WHERE r.spawned_by_task_id=? AND d.consumed_at IS NULL ORDER BY r.created_at,r.task_id""",
                    (task_id, task_id),
                )
            ]

    def record_subtask_result(self, task_id: str, result: dict[str, Any]) -> None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._active_task(conn, task_id)
            serialized = json_dumps(result)
            if row["subtask_result"] is not None and row["subtask_result"] != serialized:
                raise ValueError("result is already frozen")
            conn.execute("UPDATE task_runs SET subtask_result=? WHERE task_id=?", (serialized, task_id))

    def subtask_result(self, task_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT subtask_result FROM task_runs WHERE task_id=?", (task_id,)).fetchone()
        return json.loads(row["subtask_result"]) if row and row["subtask_result"] else None

    def subtask_report(self, task_id: str) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                """SELECT r.task_id, s.request_key, json_extract(r.task_json, '$.kind') AS kind,
                    json_extract(r.task_json, '$.workspace.revision') AS revision,
                    json_extract(r.task_json, '$.metadata.followup_of') AS followup_of, r.status, r.error,
                    r.subtask_result
                FROM task_runs r LEFT JOIN subtask_requests s ON s.task_id=r.task_id
                WHERE r.task_id=?""",
                (task_id,),
            ).fetchone()
        report = dict(row)
        result = report.pop("subtask_result")
        report = {key: value for key, value in report.items() if value is not None}
        if row["status"] in {"completed", "failed", "cancelled"} and result is not None:
            report["result"] = json.loads(result)
        return report

    def begin_context_cleanup(self, key: str, generation: int | None = None) -> list[ContextScope]:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            scope = self._ensure_scope(conn, key)
            if scope.lifecycle == "closed" or (generation is not None and scope.generation != generation):
                return []
            rows = conn.execute(
                """WITH RECURSIVE tree AS (
                SELECT * FROM context_scopes WHERE context_key=? AND generation=?
                UNION ALL SELECT c.* FROM context_scopes c JOIN tree p
                    ON c.parent_context_key=p.context_key AND c.parent_generation=p.generation
                    WHERE c.lifecycle <> 'closed'
            ) SELECT * FROM tree""",
                (key, scope.generation),
            ).fetchall()
            for row in rows:
                conn.execute("UPDATE context_scopes SET lifecycle='closing' WHERE context_key=?", (row["context_key"],))
            return [ContextScope.model_validate({**dict(row), "lifecycle": "closing"}) for row in rows]

    def closing_contexts(self) -> list[ContextScope]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM context_scopes WHERE lifecycle='closing' ORDER BY context_key"
            ).fetchall()
        return [ContextScope.model_validate(dict(row)) for row in rows]

    def tasks_for_scope(self, key: str, generation: int) -> list[TaskRunSummary]:
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM ({TASK_RUNS}) WHERE context_key=? AND context_generation=? ORDER BY created_at DESC",
                (key, generation),
            ).fetchall()
        return [_task_summary_from_row(row) for row in rows]

    def sessions_for_scope(self, key: str, generation: int) -> dict[tuple[str, str], bool]:
        """Map each bound session to whether cleanup must account for a persisted rollout."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT backend,thread_id,max(requires_rollout) AS requires_rollout FROM (
                    SELECT backend,thread_id,
                           (turn_id IS NOT NULL OR action<>'run' OR status NOT IN ('failed','cancelled')) AS requires_rollout
                    FROM task_runs WHERE context_key=? AND context_generation=? AND thread_id IS NOT NULL
                    UNION ALL
                    SELECT t.backend,t.thread_id,1 FROM task_turns t JOIN task_runs r ON r.task_id=t.task_id
                    WHERE r.context_key=? AND r.context_generation=?
                ) GROUP BY backend,thread_id""",
                (key, generation, key, generation),
            ).fetchall()
        return {(row["backend"], row["thread_id"]): bool(row["requires_rollout"]) for row in rows}

    def close_context_scope(self, key: str, generation: int) -> None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            scope = conn.execute(
                "SELECT generation,lifecycle FROM context_scopes WHERE context_key=?", (key,)
            ).fetchone()
            if scope is None or scope["generation"] != generation or scope["lifecycle"] != "closing":
                return
            descendants = conn.execute(
                """SELECT 1 FROM context_scopes WHERE parent_context_key=?
                AND parent_generation=? AND lifecycle <> 'closed'""",
                (key, generation),
            ).fetchone()
            if descendants:
                raise ValueError("context still has live descendants")
            conn.execute(
                """UPDATE task_runs SET status='cancelled',retry_at=NULL,updated_at=?
                WHERE context_key=? AND context_generation=? AND status IN ('queued','running','waiting')
                AND action <> 'cleanup'""",
                (time.time(), key, generation),
            )
            conn.execute("DELETE FROM agent_contexts WHERE context_key=?", (key,))
            conn.execute(
                """UPDATE context_scopes SET lifecycle='closed'
                WHERE context_key=? AND generation=? AND lifecycle='closing'""",
                (key, generation),
            )

    def cancel_task_tree(self, task_id: str) -> list[str]:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            ids = [task_id, *(row["task_id"] for row in self._descendants(conn, task_id))]
            self._cancel_tasks(conn, ids)
        return ids

    @staticmethod
    def _cancel_tasks(conn: sqlite3.Connection, ids: list[str]) -> None:
        conn.executemany(
            """UPDATE task_runs SET status='cancelled',retry_at=NULL,updated_at=?
            WHERE task_id=? AND status IN ('queued','running','waiting')""",
            [(time.time(), identity) for identity in ids],
        )
        StateStore._mark_finished_subtasks_closing(conn, ids)

    @staticmethod
    def _mark_finished_subtasks_closing(conn: sqlite3.Connection, ids: list[str]) -> None:
        conn.executemany(
            """UPDATE context_scopes SET lifecycle='closing' WHERE lifecycle='active' AND EXISTS (
                SELECT 1 FROM task_runs r WHERE r.task_id=? AND r.spawned_by_task_id IS NOT NULL
                    AND r.context_key=context_scopes.context_key AND r.context_generation=context_scopes.generation
                    AND r.status IN ('completed','failed','cancelled'))""",
            [(identity,) for identity in ids],
        )

    def update_task_input(self, task: AgentTask) -> None:
        with self._connect() as conn:
            # Persist the execution request so an interrupted turn can resume with the same instructions.
            conn.execute(
                "UPDATE task_runs SET task_json = ?, action = ?, updated_at = ? WHERE task_id = ?",
                (json_dumps(_task_to_json(task)), task.action.value, time.time(), task.task_id),
            )

    def bind_task_execution(
        self,
        task_id: str,
        thread_id: str,
        turn_id: str | None,
        backend: str = "codex",
        *,
        context: AgentContext | None = None,
        memory_context: dict[str, Any] | None = None,
        developer_instructions: str | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                """SELECT 1 FROM task_runs t JOIN context_scopes c
                ON t.context_key=c.context_key AND t.context_generation=c.generation
                WHERE t.task_id=? AND c.lifecycle <> 'closed'""",
                (task_id,),
            ).fetchone()
            if current is None:
                return
            conn.execute(
                "UPDATE task_runs SET backend=?,thread_id=?,turn_id=coalesce(?,turn_id),updated_at=? WHERE task_id=?",
                (backend, thread_id, turn_id, time.time(), task_id),
            )
            if turn_id is not None:
                conn.execute(
                    """INSERT OR IGNORE INTO task_turns
                    (task_id,backend,thread_id,turn_id,started_at,memory_context_json,developer_instructions)
                    VALUES (?,?,?,?,?,?,?)""",
                    (
                        task_id,
                        backend,
                        thread_id,
                        turn_id,
                        time.time(),
                        json_dumps(memory_context) if memory_context is not None else None,
                        developer_instructions,
                    ),
                )
            if context is not None:
                self._upsert_context(conn, replace_context(context, thread_id=thread_id))

    def task_turns(self, task_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM task_turns WHERE task_id=? ORDER BY started_at,turn_id", (task_id,)
                )
            ]

    def memory_source_contexts(self, domain: str) -> dict[str, tuple[str, int, float]]:
        """Resolve immutable source scopes and execution order from admitted tasks."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT task_id,context_key,context_generation,
                    coalesce((SELECT min(started_at) FROM task_turns t WHERE t.task_id=r.task_id),created_at) AS source_order
                FROM task_runs r WHERE spawned_by_task_id IS NULL
                    AND json_extract(task_json,'$.memory.write_domain')=?
                    AND json_extract(task_json,'$.kind') NOT IN ('memory_extraction','memory_consolidation','memory_reviewer')""",
                (domain,),
            ).fetchall()
        return {row["task_id"]: (row["context_key"], row["context_generation"], row["source_order"]) for row in rows}

    def memory_source_tasks(self, task_id: str) -> list[AgentTask]:
        """Completed contributions through this task, in this audience and context's execution order."""
        with self._connect() as conn:
            rows = conn.execute(
                """WITH contributions AS (
                    SELECT r.task_id,r.task_json,r.context_key,r.context_generation,
                        json_extract(r.task_json,'$.memory.write_domain') AS domain,
                        coalesce((SELECT min(started_at) FROM task_turns t WHERE t.task_id=r.task_id),
                            r.created_at) AS source_order
                    FROM task_runs r WHERE r.spawned_by_task_id IS NULL AND r.coalesced_into IS NULL
                        AND r.status='completed' AND r.action='run'
                        AND json_extract(r.task_json,'$.kind') NOT IN ('memory_extraction','memory_consolidation','memory_reviewer')
                )
                SELECT source.task_json FROM contributions source JOIN contributions target
                    ON target.task_id=? AND source.domain=target.domain
                        AND source.context_key=target.context_key
                        AND source.context_generation=target.context_generation
                WHERE (source.source_order,source.task_id) <= (target.source_order,target.task_id)
                ORDER BY source.source_order,source.task_id""",
                (task_id,),
            ).fetchall()
        return [AgentTask.model_validate_json(row["task_json"]) for row in rows]

    def idle_memory_sources(self, idle_before: float) -> list[AgentTask]:
        """Latest completed contribution per idle audience/context/generation; tasks are the backlog."""
        with self._connect() as conn:
            rows = conn.execute(
                """WITH contributions AS (
                    SELECT r.*, row_number() OVER (
                        PARTITION BY json_extract(task_json,'$.memory.write_domain'),context_key,context_generation
                        ORDER BY coalesce((SELECT min(started_at) FROM task_turns t WHERE t.task_id=r.task_id),
                                          created_at) DESC,task_id DESC
                    ) AS position
                    FROM task_runs r WHERE spawned_by_task_id IS NULL AND action='run' AND status='completed'
                        AND json_extract(task_json,'$.memory.write_domain') IS NOT NULL
                        AND json_extract(task_json,'$.kind') NOT IN ('memory_extraction','memory_consolidation','memory_reviewer')
                        AND EXISTS (SELECT 1 FROM task_turns t WHERE t.task_id=r.task_id)
                )
                SELECT source.task_json FROM contributions source WHERE position=1
                    AND NOT EXISTS (
                        SELECT 1 FROM task_runs activity
                        WHERE activity.context_key=source.context_key
                            AND activity.context_generation=source.context_generation
                            AND activity.action='run' AND (
                                activity.status IN ('queued','running','waiting') OR activity.updated_at>?
                            )
                    )
                ORDER BY source.updated_at,source.task_id""",
                (idle_before,),
            ).fetchall()
        return [AgentTask.model_validate_json(row["task_json"]) for row in rows]

    def mark_task_done(
        self, result: TaskRunResult, *, followup: AgentTask | None = None, consumed_subtasks: tuple[str, ...] = ()
    ) -> bool:
        return self._update_task(
            result.task_id,
            result.status,
            backend=result.backend,
            thread_id=result.thread_id,
            turn_id=result.turn_id,
            event_worktree=result.event_worktree,
            error=result.error,
            final_message=result.final_message,
            followup=followup,
            consumed_subtasks=consumed_subtasks,
        )

    def mark_task_failed(self, task_id: str, error: str) -> None:
        self._update_task(task_id, TaskStatus.FAILED, error=error)

    def defer_task_retry(self, task_id: str, error: str, retry_at: float) -> bool:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._active_task(conn, task_id)
            except ValueError:
                return False
            conn.execute(
                """UPDATE task_runs SET status='waiting', retry_count=retry_count+1,
                    retry_at=?, error=?, updated_at=? WHERE task_id=?""",
                (retry_at, error, time.time(), task_id),
            )
            return True

    def mark_task_interrupted(self, task_id: str, error: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """UPDATE task_runs SET status='queued', error=?, updated_at=?
                   WHERE task_id=? AND status IN ('queued', 'running')""",
                (error, time.time(), task_id),
            )

    def unfinished_tasks(self) -> list[AgentTask]:
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT task_json FROM task_runs
                   WHERE status IN ('queued', 'running', 'waiting') AND coalesced_into IS NULL
                   ORDER BY created_at, task_id"""
            ).fetchall()
        return [AgentTask.model_validate(json.loads(row["task_json"])) for row in rows]

    def task_run(self, task_id: str) -> TaskRunSummary:
        with self._connect() as conn:
            row = conn.execute(f"SELECT * FROM ({TASK_RUNS}) WHERE task_id=?", (task_id,)).fetchone()
        return _task_summary_from_row(row)

    def task_request(self, task_id: str) -> AgentTask:
        with self._connect() as conn:
            row = conn.execute("SELECT task_json FROM task_runs WHERE task_id=?", (task_id,)).fetchone()
        return AgentTask.model_validate(json.loads(row["task_json"]))

    def freeze_task_input(self, task_id: str, name: str, value: Any) -> None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._active_task(conn, task_id)
            task = json.loads(row["task_json"])
            inputs = task["metadata"]["inputs"]
            if inputs[name] is not None:
                if inputs[name] != value:
                    raise ValueError(f"task input {name} is already frozen")
                return
            inputs[name] = value
            conn.execute("UPDATE task_runs SET task_json=? WHERE task_id=?", (json_dumps(task), task_id))

    def task_status(self, task_id: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute("SELECT status FROM task_runs WHERE task_id = ?", (task_id,)).fetchone()
        return str(row["status"]) if row is not None else None

    def task_backend(self, task_id: str) -> str:
        with self._connect() as conn:
            row = conn.execute(f"SELECT backend FROM ({TASK_RUNS}) WHERE task_id=?", (task_id,)).fetchone()
        return row["backend"]

    def find_task_by_dedupe_key(self, dedupe_key: str) -> TaskRunSummary | None:
        with self._connect() as conn:
            row = conn.execute(
                f"""
                SELECT task_id, dedupe_key, context_key, backend, action, status, event_worktree, thread_id, turn_id, error,
                    created_at, updated_at, task_json, retry_count, retry_at
                FROM ({TASK_RUNS}) WHERE dedupe_key = ?
                """,
                (dedupe_key,),
            ).fetchone()
        return _task_summary_from_row(row) if row is not None else None

    def active_task_for_context(
        self,
        context_key: str,
        *,
        exclude_task_id: str | None = None,
        since: float | None = None,
        statuses: tuple[str, ...] = (TaskStatus.QUEUED.value, TaskStatus.RUNNING.value),
    ) -> TaskRunSummary | None:
        if not statuses:
            return None
        where = ["context_key = ?", f"status IN ({', '.join('?' for _ in statuses)})"]
        values: list[Any] = [context_key, *statuses]
        if exclude_task_id is not None:
            where.append("task_id <> ?")
            values.append(exclude_task_id)
        if since is not None:
            where.append("created_at >= ?")
            values.append(since)
        sql = f"""
            SELECT task_id, dedupe_key, context_key, backend, action, status, event_worktree, thread_id, turn_id, error,
                created_at, updated_at, task_json, retry_count, retry_at
            FROM ({TASK_RUNS})
            WHERE {" AND ".join(where)}
            ORDER BY created_at ASC
            LIMIT 1
        """
        with self._connect() as conn:
            row = conn.execute(sql, values).fetchone()
        return _task_summary_from_row(row) if row is not None else None

    def try_acquire_context_lease(
        self,
        context_key: str,
        *,
        owner_id: str,
        task_id: str,
        ttl_seconds: float,
    ) -> bool:
        now = time.time()
        expires_at = now + ttl_seconds
        with self._connect() as conn:
            try:
                conn.execute(
                    """
                    INSERT INTO context_leases (
                        context_key, owner_id, task_id, acquired_at, heartbeat_at, expires_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (context_key, owner_id, task_id, now, now, expires_at),
                )
                return True
            except sqlite3.IntegrityError:
                row = conn.execute(
                    """
                    SELECT owner_id, task_id, expires_at FROM context_leases
                    WHERE context_key = ?
                    """,
                    (context_key,),
                ).fetchone()
                if row is None:
                    return False
                if str(row["owner_id"]) == owner_id and str(row["task_id"]) == task_id:
                    conn.execute(
                        """
                        UPDATE context_leases
                        SET heartbeat_at = ?, expires_at = ?
                        WHERE context_key = ? AND owner_id = ? AND task_id = ?
                        """,
                        (now, expires_at, context_key, owner_id, task_id),
                    )
                    return True
                if float(row["expires_at"]) > now:
                    return False
                cur = conn.execute(
                    """
                    UPDATE context_leases
                    SET owner_id = ?, task_id = ?, acquired_at = ?, heartbeat_at = ?, expires_at = ?
                    WHERE context_key = ? AND expires_at <= ?
                    """,
                    (owner_id, task_id, now, now, expires_at, context_key, now),
                )
                return cur.rowcount > 0

    def heartbeat_context_lease(
        self,
        context_key: str,
        *,
        owner_id: str,
        task_id: str,
        ttl_seconds: float,
    ) -> bool:
        now = time.time()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE context_leases
                SET heartbeat_at = ?, expires_at = ?
                WHERE context_key = ? AND owner_id = ? AND task_id = ?
                """,
                (now, now + ttl_seconds, context_key, owner_id, task_id),
            )
            return cur.rowcount > 0

    def release_context_lease(self, context_key: str, *, owner_id: str, task_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                """
                DELETE FROM context_leases
                WHERE context_key = ? AND owner_id = ? AND task_id = ?
                """,
                (context_key, owner_id, task_id),
            )
            return cur.rowcount > 0

    def get_context_lease(self, context_key: str) -> ContextLease | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT context_key, owner_id, task_id, acquired_at, heartbeat_at, expires_at
                FROM context_leases WHERE context_key = ?
                """,
                (context_key,),
            ).fetchone()
        return ContextLease.model_validate(dict(row)) if row is not None else None

    def release_context_leases_for_owner(self, owner_id: str) -> int:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM context_leases WHERE owner_id = ?", (owner_id,))
            return cur.rowcount

    def coalesced_tasks_for(self, active_task_id: str) -> list[CoalescedTaskRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT task_id, task_json, created_at
                FROM task_runs
                WHERE coalesced_into = ?
                ORDER BY created_at ASC
                """,
                (active_task_id,),
            ).fetchall()
        tasks: list[CoalescedTaskRecord] = []
        for row in rows:
            try:
                task = json.loads(row["task_json"])
            except json.JSONDecodeError:
                task = {}
            if not isinstance(task, dict):
                task = {}
            tasks.append(
                CoalescedTaskRecord(
                    task_id=row["task_id"],
                    task=task,
                    created_at=float(row["created_at"]),
                )
            )
        return tasks

    def get_context(self, context_key: str) -> AgentContext | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT context_key, backend, thread_id, session_worktree, workspace_key, revision, memory_key
                FROM agent_contexts WHERE context_key = ?
                """,
                (context_key,),
            ).fetchone()
        if row is None:
            return None
        return AgentContext(
            backend=row["backend"],
            context_key=row["context_key"],
            thread_id=row["thread_id"],
            session_worktree=Path(row["session_worktree"]) if row["session_worktree"] else None,
            workspace_key=row["workspace_key"],
            revision=row["revision"],
            memory_key=row["memory_key"],
        )

    def upsert_context(self, context: AgentContext) -> None:
        with self._connect() as conn:
            self._upsert_context(conn, context)

    @staticmethod
    def _upsert_context(conn: sqlite3.Connection, context: AgentContext) -> None:
        now = time.time()
        conn.execute(
            """
            INSERT INTO agent_contexts (
                context_key, backend, thread_id, session_worktree, workspace_key, revision, memory_key, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(context_key) DO UPDATE SET
                backend = excluded.backend,
                thread_id = excluded.thread_id,
                session_worktree = excluded.session_worktree,
                workspace_key = excluded.workspace_key,
                revision = excluded.revision,
                memory_key = excluded.memory_key,
                updated_at = excluded.updated_at
            """,
            (
                context.context_key,
                context.backend,
                context.thread_id,
                str(context.session_worktree) if context.session_worktree else None,
                context.workspace_key,
                context.revision,
                context.memory_key,
                now,
                now,
            ),
        )

    def delete_context(self, context_key: str) -> AgentContext | None:
        context = self.get_context(context_key)
        with self._connect() as conn:
            conn.execute("DELETE FROM agent_contexts WHERE context_key = ?", (context_key,))
        return context

    def list_contexts(self) -> list[AgentContext]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT context_key, backend, thread_id, session_worktree, workspace_key, revision, memory_key
                FROM agent_contexts ORDER BY context_key
                """
            ).fetchall()
        return [
            AgentContext(
                backend=row["backend"],
                context_key=row["context_key"],
                thread_id=row["thread_id"],
                session_worktree=Path(row["session_worktree"]) if row["session_worktree"] else None,
                workspace_key=row["workspace_key"],
                revision=row["revision"],
                memory_key=row["memory_key"],
            )
            for row in rows
        ]

    def has_restricted_memory(self) -> bool:
        with self._connect() as conn:
            return (
                conn.execute("""SELECT 1 FROM task_runs,
                json_each(json_extract(task_json, '$.memory.read_domains')) domain
                WHERE domain.value <> 'public' LIMIT 1""").fetchone()
                is not None
            )

    def recent_tasks(self, limit: int = 20) -> list[TaskRunSummary]:
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT task_id, dedupe_key, context_key, backend, action, status, event_worktree, thread_id, turn_id, error,
                    created_at, updated_at, spawned_by_task_id, context_generation, task_json, retry_count, retry_at
                FROM ({TASK_RUNS}) ORDER BY updated_at DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [_task_summary_from_row(row) for row in rows]

    def dashboard_snapshot(self, *, recent_limit: int = 50, backlog_limit: int = 100) -> DashboardSnapshot:
        now = time.time()
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT task_id, dedupe_key, context_key, backend, action, status, event_worktree, thread_id, turn_id, error,
                    created_at, updated_at, task_json, retry_count, retry_at
                FROM ({TASK_RUNS})
                ORDER BY updated_at DESC
                """
            ).fetchall()
            context_count = int(conn.execute("SELECT COUNT(*) AS count FROM agent_contexts").fetchone()["count"])
            active_lease_count = int(
                conn.execute(
                    "SELECT COUNT(*) AS count FROM context_leases WHERE expires_at > ?",
                    (now,),
                ).fetchone()["count"]
            )

        items = [_dashboard_task_from_row(row, now=now) for row in rows]
        status_counts = {status.value: 0 for status in TaskStatus}
        action_counts = {action.value: 0 for action in TaskAction}
        plugin_counts: dict[str, DashboardPluginSummary] = {}
        for item in items:
            status_counts[item.status] = status_counts.get(item.status, 0) + 1
            action_counts[item.action] = action_counts.get(item.action, 0) + 1
            current = plugin_counts.get(item.plugin_id)
            if current is None:
                current = DashboardPluginSummary(plugin_id=item.plugin_id)
            plugin_counts[item.plugin_id] = current.model_copy(
                update={
                    "total": current.total + 1,
                    item.status: getattr(current, item.status, 0) + 1,
                    "last_updated_at": max(current.last_updated_at or 0, item.updated_at),
                }
            )

        queued = status_counts.get(TaskStatus.QUEUED.value, 0)
        running = status_counts.get(TaskStatus.RUNNING.value, 0)
        completed = status_counts.get(TaskStatus.COMPLETED.value, 0)
        failed = status_counts.get(TaskStatus.FAILED.value, 0)
        backlog = sorted(
            [
                item
                for item in items
                if item.status in {TaskStatus.QUEUED.value, TaskStatus.RUNNING.value, TaskStatus.WAITING.value}
            ],
            key=lambda item: (item.status != TaskStatus.RUNNING.value, item.created_at),
        )[:backlog_limit]
        plugins = tuple(sorted(plugin_counts.values(), key=lambda item: item.last_updated_at or 0, reverse=True))
        return DashboardSnapshot(
            generated_at=now,
            totals=DashboardTotals(
                total=len(items),
                queued=queued,
                running=running,
                completed=completed,
                failed=failed,
                waiting=status_counts[TaskStatus.WAITING.value],
                cancelled=status_counts[TaskStatus.CANCELLED.value],
                backlog=queued + running + status_counts[TaskStatus.WAITING.value],
                contexts=context_count,
                active_leases=active_lease_count,
            ),
            status_counts=status_counts,
            action_counts=action_counts,
            plugins=plugins,
            backlog=tuple(backlog),
            recent=tuple(items[:recent_limit]),
        )

    def _update_task(
        self,
        task_id: str,
        status: TaskStatus,
        *,
        event_worktree: Path | None = None,
        backend: str | None = None,
        thread_id: str | None = None,
        turn_id: str | None = None,
        error: str | None = None,
        final_message: str | None = None,
        followup: AgentTask | None = None,
        consumed_subtasks: tuple[str, ...] = (),
    ) -> bool:
        updates = ["status = ?", "updated_at = ?", "error = ?"]
        values: list[Any] = [status.value, time.time(), error]
        if status in {TaskStatus.RUNNING, TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED}:
            updates.append("retry_at = NULL")
        if status is TaskStatus.COMPLETED and final_message is not None:
            updates.append(
                "subtask_result = CASE WHEN spawned_by_task_id IS NOT NULL "
                "THEN coalesce(subtask_result, ?) ELSE subtask_result END"
            )
            values.append(json_dumps({"summary": final_message, "artifacts": [], "data": {}}))
        if backend is not None:
            updates.append("backend = ?")
            values.append(backend)
        if event_worktree is not None:
            updates.append("event_worktree = ?")
            values.append(str(event_worktree))
        if thread_id is not None:
            updates.append("thread_id = ?")
            values.append(thread_id)
        if turn_id is not None:
            updates.append("turn_id = ?")
            values.append(turn_id)
        values.append(task_id)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            updated = conn.execute(
                f"""UPDATE task_runs SET {", ".join(updates)} WHERE task_id = ? AND status <> 'cancelled'
                    AND (action IN ('cleanup','ignored') OR EXISTS (
                        SELECT 1 FROM context_scopes c WHERE c.context_key=task_runs.context_key
                        AND c.generation=task_runs.context_generation AND c.lifecycle='active'
                    ))""",
                values,
            )
            if status is TaskStatus.FAILED and updated.rowcount:
                # A restart must never see a failed owner with active descendants.
                self._cancel_tasks(conn, [row["task_id"] for row in self._descendants(conn, task_id)])
            if updated.rowcount and status in {TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED}:
                # Persist cleanup intent with the terminal result, including across a crash.
                self._mark_finished_subtasks_closing(conn, [task_id])
            if updated.rowcount:
                conn.executemany(
                    """UPDATE subtask_deliveries SET consumed_at=?
                    WHERE parent_task_id=? AND child_task_id=?""",
                    [(time.time(), task_id, child) for child in consumed_subtasks],
                )
            if updated.rowcount and status is TaskStatus.COMPLETED and followup is not None:
                if followup.execution is None:
                    raise ValueError("followup execution must be resolved before admission")
                followup_backend = followup.execution.backend
                scope = self._ensure_scope(conn, followup.context_key, reopen=True)
                followup = followup.model_copy(update={"context_generation": scope.generation})
                now = time.time()
                conn.execute(
                    """INSERT INTO task_runs
                    (task_id,dedupe_key,context_key,action,status,backend,task_json,created_at,updated_at,context_generation)
                    VALUES (?,?,?,?,'queued',?,?,?,?,?) ON CONFLICT(task_id) DO NOTHING""",
                    (
                        followup.task_id,
                        followup.dedupe_key,
                        followup.context_key,
                        followup.action.value,
                        followup_backend,
                        followup.model_dump_json(),
                        now,
                        now,
                        scope.generation,
                    ),
                )
            return bool(updated.rowcount)


def replace_context(context: AgentContext, **changes: Any) -> AgentContext:
    return context.model_copy(update=changes)


def _task_summary_from_row(row: sqlite3.Row) -> TaskRunSummary:
    task = json.loads(row["task_json"])
    return TaskRunSummary.model_validate({**dict(row), "kind": task["kind"], "execution": task["execution"]})


def _dashboard_task_from_row(row: sqlite3.Row, *, now: float) -> DashboardTaskItem:
    task = _json_object(row["task_json"])
    metadata = task.get("metadata") if isinstance(task.get("metadata"), dict) else {}
    assert isinstance(metadata, dict)
    return DashboardTaskItem(
        task_id=str(row["task_id"]),
        dedupe_key=str(row["dedupe_key"]) if row["dedupe_key"] is not None else None,
        plugin_id=_dashboard_plugin_id(metadata),
        action=str(row["action"]),
        status=str(row["status"]),
        context_key=str(row["context_key"]),
        title=task_title(task),
        source=_dashboard_source(metadata),
        thread_id=str(row["thread_id"]) if row["thread_id"] is not None else None,
        turn_id=str(row["turn_id"]) if row["turn_id"] is not None else None,
        error=str(row["error"]) if row["error"] is not None else None,
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
        age_seconds=max(0.0, now - float(row["created_at"])),
        retry_count=int(row["retry_count"]),
        retry_at=row["retry_at"],
    )


def _json_object(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _dashboard_plugin_id(metadata: dict[str, Any]) -> str:
    plugin_id = metadata.get("plugin_id") or metadata.get("source_plugin_id")
    if isinstance(plugin_id, str) and plugin_id.strip():
        return plugin_id.strip()
    return "core"


def _dashboard_source(metadata: dict[str, Any]) -> str | None:
    request = metadata.get("request")
    if isinstance(request, dict):
        repo = request.get("repo")
        if isinstance(repo, str) and repo:
            return repo
    pull_request = metadata.get("pull_request")
    if isinstance(pull_request, dict):
        repo = pull_request.get("repo")
        number = pull_request.get("number")
        if repo and number:
            return f"{repo}#{number}"
        if repo:
            return str(repo)
    return None


def _task_to_json(task: AgentTask) -> dict[str, Any]:
    return task.model_dump(mode="json")
