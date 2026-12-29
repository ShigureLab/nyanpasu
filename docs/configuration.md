# Configuration

The [quick start](../README.md#quick-start) uses the defaults. To customize them, create `~/.nyanpasu/config.toml` and restart the service.

Set `NYANPASU_HOME` to choose another directory for `config.toml`, state, logs, managed workspaces and memory. Its default is `~/.nyanpasu`. Nyanpasu rejects `state_dir` in TOML.

The [full example](../examples/config.toml) enables both GitHub plugins, including review publication, and uses several models. Copy the sections you need and replace the example identities, repository paths and model names.

## Backends

The built-in backend names are [`codex`](../DEPENDENCIES/codex.md), [`claude`](../DEPENDENCIES/claude-code.md) and [`agy`](../DEPENDENCIES/agy.md). Install and authenticate the CLI for each backend you use. To change the default for all tasks, set one field.

```toml
[tasks.defaults.execution]
backend = "claude"
```

To customize a backend's process, model defaults or driver options, declare it under `backends.<name>`. Explicit backend tables replace the built-in list, so include every backend you reference. Multiple names can use the same driver.

```toml
[backends.codex]
driver = "codex"

[backends.codex.defaults]
reasoning = "high"

[backends.claude]
driver = "claude-code"

[backends.claude.process]
pass_env = ["ANTHROPIC_API_KEY", "NYANPASU_GITHUB_TOKEN"]

[tasks.defaults.execution]
backend = "codex"

[tasks.kinds."github_reviewer.review".execution]
backend = "claude"
```

- `process.command` replaces the driver's entire command. Supply an argument array. Nyanpasu runs it without a shell.
- `process.pass_env` forwards named service variables. `process.env` overrides them with literal strings or commands such as `GH_TOKEN = { cmd = ["gh", "auth", "token"] }`.
- Codex defaults to `sandbox = "workspace-write"`, `approval_policy = "on-request"` and `approvals_reviewer = "auto_review"`. Claude Code defaults to `permission_mode = "auto"`.
- Claude Code's `backends.<name>.options.fallback_models` accepts up to three model names or entries like `{ model = "your-backup-model", reasoning = "medium" }`. Omitted fallback reasoning inherits the task's setting.

### Environment overrides

Use `NYANPASU__SECTION__FIELD` to override TOML settings. Values follow TOML syntax. Use TOML arrays for lists and quote strings that look like numbers or booleans. Child-process environment variables keep their original spelling.

```bash
export NYANPASU__TASKS__DEFAULTS__EXECUTION__BACKEND=claude
export NYANPASU__BACKENDS__CODEX__PROCESS__ENV__GH_PROMPT_DISABLED='"1"'
```

### Native session homes

Workers use the service account's native `HOME`, configuration, credentials, skills, plugins, and caches. `backends.<name>.process.env` can set `CODEX_HOME` or `CLAUDE_CONFIG_DIR` when the CLI uses a custom configuration directory. Nyanpasu does not copy configuration or create per-context homes. Sessions retain separate thread IDs, managed workspaces, and Nyanpasu memory audiences.

Nyanpasu disables native automatic memory for Codex and Claude Code workers. It excludes worker threads from Codex memory generation without changing interactive CLI settings. Service administrative environment variables are filtered from workers. Backend processes run directly with the service user's filesystem access and the native CLI's configured permissions.

Nyanpasu includes its service identity and behavior in the default task instructions. Each CLI discovers project rules and skills in its own environment. Repository rules come from the task workspace and can change with the checked-out revision. See [Claude Code](../DEPENDENCIES/claude-code.md) for its project file selection.

## GitHub plugins

The [source installation](../DEPENDENCIES/nyanpasu.md) includes the GitHub packages. Choose which plugins to run in `plugins.enabled` and configure each under `plugins.settings.<id>`.

- [GitHub reviewer](../packages/nyanpasu-github-reviewer/README.md#config) (`github_reviewer`) accepts [webhooks and polling events](../packages/nyanpasu-github-reviewer/README.md#run) and maintains a [review dashboard](../packages/nyanpasu-github-reviewer/README.md#review-dashboard) on each PR.
- [GitHub PR maker](../packages/nyanpasu-github-pr-maker/README.md#config) (`github_pr_maker`) accepts [task requests](../packages/nyanpasu-github-pr-maker/README.md#api) and can follow up on PRs it creates.

Install the [tools and skills](../DEPENDENCIES/index.md#installation-order) for your workflow. Configure [GitHub credentials](../packages/nyanpasu-github/README.md) for both the plugin and the agent. `integrations.github` supplies plugin-side API calls. If the agent needs a token for shell commands, pass it through the selected backend's `process.env` or `process.pass_env`.

The default [repository memory](memory.md#access) is shared within each repository. Set a server token before running these tasks, even on localhost.

## Authentication

The local service allows unauthenticated access by default. Set a random bearer token before allowing remote access or using non-public memory. Generate one with `uv run python -c 'import secrets; print(secrets.token_urlsafe(32))'`.

To listen on all interfaces, replace the placeholder below with your token. Keep the default host `127.0.0.1` for local use.

```toml
[server]
host = "0.0.0.0"
port = 8765
token = "replace-with-a-random-token"
```

Alternatively, set `NYANPASU__SERVER__TOKEN` in the service environment. It overrides `server.token`. An empty token is rejected. Restart after changing the token or listening address. Use HTTPS through a reverse proxy on untrusted networks.

When authentication is enabled, send the token in the `Authorization` header for `/api/*`, `/tasks`, `/contexts` and plugin routes, including exports and content downloads. The service ignores tokens in query strings. The Dashboard page, its static assets and `/health` remain public.

```bash
curl -H "Authorization: Bearer $NYANPASU__SERVER__TOKEN" http://127.0.0.1:8765/tasks
```

The [Dashboard](dashboard.md) stores the token in browser local storage. **Sign out** removes it and clears the displayed data.

A plugin that handles its own authentication can register a router with `require_auth=False`. The GitHub reviewer does this for its webhook when `webhook_secret` is configured. GitHub deliveries then use their HMAC signature. Otherwise the webhook uses the same authentication as the service.

## Task routing

When Nyanpasu accepts a task, it records the execution settings. For each field, the first applicable value wins.

1. Request override, such as `--target` on the CLI
2. `tasks.kinds.<kind>.execution`
3. `tasks.defaults.execution`
4. `backends.<name>.defaults` for the selected backend

Only model and reasoning settings for the chosen backend apply. If either is unset, the native CLI decides. A child task resolves its own kind and overrides independently. The turn timeout defaults to 3600 seconds. Override `tasks.defaults.limits.turn_timeout_seconds` for a specific kind with `tasks.kinds.<kind>.limits.turn_timeout_seconds`.

To see which settings apply, use `explain-target` or open [Runtime → Policies](dashboard.md#runtime-and-usage). A provider fallback can change the model that actually runs.

```bash
uv run nyanpasu explain-target --kind github_reviewer.review
```

For a single [task file](../README.md#run-a-task), you can specify just a backend (`--target agy`) or include model and reasoning (`--target codex/your-model:high`).

### Concurrency

Each service instance applies two limits across all backends.

- `runtime.concurrency` (default 4) limits root task trees. Descendants share the root slot, including while the parent waits.
- `runtime.turn_concurrency` (default 32) limits simultaneous turns across roots, nested subtasks and background memory jobs. A turn holds a slot from workspace preparation through finalization. Tasks release the slot while waiting for children or a retry.

### Recovery and retries

Queued and interrupted tasks retain their admitted target across configuration changes and resume their original native session and workspace. Newly admitted work uses the new settings. After an unclean exit, recovery waits for any remaining context lease to expire. Completed and failed tasks are not retried, and tasks from disabled plugins remain queued.

On a Codex `serverOverloaded` error, Nyanpasu retries up to five times after approximately 1, 2, 4, 8, and 15 minutes, with up to 20% additional jitter. The task remains `waiting` during backoff and releases its execution slot while retaining its context lease, native conversation, workspace, and existing children. Retry counts and deadlines survive restarts and appear as `retry_count` and `retry_at` in `/tasks` and `/api/dashboard`. Cleanup cancels pending retries. Authentication errors, exhausted usage limits, and other failures retain their normal failure behavior.

### Session cleanup

Related tasks reuse a workspace and native conversation while the backend and memory access stay the same. Nyanpasu stores task and session references in SQLite. Each backend keeps its own conversation history.

When a context closes, Nyanpasu calls the cleanup hook for all of its native sessions, including those from earlier backends, before removing the workspace. Codex archives sessions through its native RPC. Claude Code and Antigravity retain local conversations. The Dashboard can still read archived history.

One-shot [memory jobs](memory.md#background-jobs) archive each session as soon as the call returns, before the next evidence chunk or summary retry. A failed job cleans up remaining sessions. An interrupted call retains its session for recovery. See also [subtask cleanup](plugins.md#follow-up-on-a-result).

## Service commands

Start the service with `uv run nyanpasu serve`. To run the application factory directly, use `uv run uvicorn nyanpasu.web:app_from_env --factory`.

Inspect local state with `uv run nyanpasu status`. For a running service, query the following endpoints. Include the [authorization header](#authentication) on protected routes.

```bash
curl http://127.0.0.1:8765/health
curl http://127.0.0.1:8765/tasks
curl http://127.0.0.1:8765/contexts
```

## Upgrade notes

When upgrading, remove `instruction_docs` from plugin and repository settings. Nyanpasu no longer reads those files. Keep trusted service policy in the plugin's `developer_instructions` and project conventions in the CLI's native files. Existing conversations keep their history.

When upgrading from separate context homes, stop the service and merge their native session histories into the selected CLI directories before restarting. Preserve Codex rollout files and its SQLite thread/history records together, including compressed rollouts. Remove the obsolete `backends.<name>.home` configuration blocks. State schema 4 removes the old session-to-home index but leaves native CLI files in place.

Before starting the service with existing memory, check the [memory format and rebuild instructions](memory.md).
