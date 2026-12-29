# Writing a plugin

Plugins translate events into tasks and handle the results. Nyanpasu queues the tasks, manages workspaces and runs the selected agent. For a complete example, see the [GitHub PR maker](../packages/nyanpasu-github-pr-maker/README.md) and its [implementation](../packages/nyanpasu-github-pr-maker/src/nyanpasu_github_pr_maker/plugin.py).

## Register a plugin

Expose a [`NyanpasuPlugin`](../src/nyanpasu/plugins.py) in the `nyanpasu.plugins` entry point group in your package's `pyproject.toml`.

```toml
[project.entry-points."nyanpasu.plugins"]
my_plugin = "my_package:plugin"
```

Export a plugin instance or factory. Enable its ID in `plugins.enabled` and put its settings under `plugins.settings.<id>`. The runtime validates settings with `config_model` before calling `setup`. Set it to `None` to receive a dictionary.

Use `setup` to register routes and hooks, and `shutdown` to stop background work. This sketch assumes your plugin defines a router, configuration model and result handler.

```python
class MyPlugin:
    id = "my_plugin"
    config_model = MyPluginConfig

    async def setup(self, runtime, config):
        runtime.add_router(router, prefix="/plugins/my-plugin")
        runtime.add_post_process_hook(self.id, after_task)

    async def shutdown(self): ...


plugin = MyPlugin()
```

Plugin routes inherit [server authentication](configuration.md#authentication) by default.

## Submit a task

Create an [`AgentTask`](../src/nyanpasu/models.py) for each event. Give it a unique `task_id` and use a stable `context_key` for related events, such as all updates to one pull request. Nyanpasu processes tasks in the same context one at a time.

```python
task = AgentTask(
    task_id="event-123",
    action=TaskAction.RUN,
    context_key="my-domain:object-456",
    kind="my_plugin.handle",
    execution_override=ExecutionOverride(backend="codex", reasoning="high"),
    prompt="Review or handle this event.",
    developer_instructions="Continue this object's task across turns and follow the configured publication policy.",
    workspace=WorkspaceRef(
        key="owner/repo",
        local_path=Path("/path/to/repo"),
        remote="https://github.com/owner/repo.git",
        ref="pull/123/head",
        revision="abc123",
    ),
    dedupe_key="event-123",
    metadata={"plugin_id": "my_plugin"},
)
```

Call `await runtime.submit(task)` to queue the task. Nyanpasu runs the task and calls the post-process hooks registered for `metadata["plugin_id"]`.

Nyanpasu combines the built-in service instructions with the plugin's `developer_instructions`. Use `prompt` for the current request and changing facts. The backend handles native project files and skills. The [Dashboard’s **Prompts** tab](dashboard.md#sessions) shows how each backend records task instructions.

For repository tasks, the default `workspace_policy = "context"` reuses one Git worktree per context. It shares the base repository's objects and resets to `workspace.revision` or `workspace.ref` before each run. Use `workspace_policy = "event_snapshot"` for a disposable per-event workspace. A task without a repository uses a scratch directory.

For GitHub integrations, [nyanpasu-github](../packages/nyanpasu-github/README.md) supplies shared repository settings, workspace references, webhook signature verification and task helpers. Plugins can also define [memory policies](memory.md#plugin-policies).

## Prepare and merge events

Plugins that need current external state before execution can register `runtime.add_task_preparer(self.id, self.prepare_task)`. The async preparer receives `(task, coalesced_tasks, context)` after the context lease is acquired, and returns a task with the current workspace, instructions, and message. Keep the task ID and context key unchanged. If the work no longer applies, return a task with `TaskAction.IGNORED`.

Task merging is opt-in with a `coalesce_key` and requires a registered preparer. Compatible queued tasks with the same key, plugin, context, execution target, and memory audience can merge within `runtime.coalesce_window_seconds`. An incoming task with `coalesce_until_started = true` can also merge into a compatible task that has been queued longer. The preparer owns the domain-specific merge. Ordinary tasks remain separate. Recording and merging happen in one transaction. The window does not delay task execution.

For active Codex and Antigravity ACP turns, plugins can set a matching `steer_key` and register `runtime.add_task_preparer(self.id, self.prepare_task, steer=self.render_update)`. The synchronous renderer receives the active task and a tuple of incoming tasks. Return a short update or an empty string for requests already covered. At turn start the runtime also checks the next queued batch, including events received during preparation or a child wait. Every event must match the active scope, task kind, plugin, execution target and memory audience. Incompatible batches and rejected updates stay queued.

## Managed subtasks

An agent can create, inspect, await, cancel and complete owned subtasks using the task control command. The command stays the same across turns. Each backend process receives a private `NYANPASU_CONTROL_FILE` path that expires when its turn ends. Allow the CLI’s shell to inherit this variable. Closing a context stops and reclaims its descendants. Frozen evidence remains available from task details in the Dashboard.

See [concurrency limits](configuration.md#concurrency) for how parent and child turns share capacity.

### Create and await children

1. `create` returns immediately so the parent can continue independent work.
2. When the parent needs results, it calls `await` and ends its turn. The default mode waits for `"all"` children. With `"any"`, the parent receives finished results while other children keep running.
3. A child calls `complete` to freeze its evidence. Its turn must end before the task becomes terminal. Failures and cancellations carry their own status.

At the end of a parent turn, the runtime also checks for unconsumed direct children, including those already finished. It acknowledges delivery when the receiving turn succeeds. An interrupted turn receives the evidence again after restart, so verify completed actions before repeating side effects.

The parent receives the child's task ID, request key, kind, pinned revision when available, and terminal status with its frozen result or error. Use `inspect` to list descendants, or pass a `task_id` for its result and available input keys. To verify an assignment, request specific fields such as `{"task_id":"…","input_keys":["review_scope"]}`.

### Follow up on a result

Use `followup` with a finished direct child's `task_id`, a new `request_key` and a `message` to continue its original native conversation. Await the returned run ID for the new answer. Any earlier ID for that child addresses its latest round. Repeating the same request key and message for the same target returns the existing run.

Each round keeps its own result and artifacts. The service recreates the workspace at the original revision, so save any files needed later as completion artifacts. A child must have a saved native session and, for a repository workspace, a recorded revision. A new round uses the current settings for that task kind and retains the original explicit execution overrides. Continuing the session requires the same backend.

When a subtask ends, the service archives its session and removes its workspace. It keeps task records, frozen results and copied artifacts. Waiting and interrupted subtasks retain their workspaces for recovery. The service retries unfinished cleanup on startup.

### Task control tools

Task actions are registered as `ToolSpec` definitions containing their description, Pydantic input model, handler and availability predicate. The runtime lists available actions from these definitions and checks the same predicate before validating and executing a request. `complete` is available only to children. Memory actions require enabled memory and authorized read domains.

Plugins register their tools through `runtime.add_task_control_tools(plugin_id, tools)`, and only tasks belonging to that plugin receive them. The reviewer exposes its scope, publication verification and CI refresh tools only to roots. Descendant ownership and memory source authorization are checked during execution.

For example, the [GitHub reviewer](../packages/nyanpasu-github-reviewer/README.md#review-flow) uses `review-inventory` to read the changed files in a pinned Git range. The parent assigns each code-review child a unique list of paths within that range. Children can read related files for context. An independent designer receives the original requirements and an isolated snapshot of the merge base, with memory disabled.

See the [reviewer evaluation cases](../evals/reviewer/README.md) for examples of how to test review behavior.
