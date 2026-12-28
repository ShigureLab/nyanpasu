<p align="center">
  <img src="frontend/dashboard/public/logo.png" alt="Nyanpasu logo" width="128" height="128" />
</p>

<h1 align="center">Nyanpasu</h1>

<p align="center">A plugin-oriented agent service.</p>

The core runtime is deliberately generic: it accepts events from plugins, turns them into `AgentTask` objects, prepares one reusable workspace per context, reuses native agent sessions per context, records state in SQLite, and runs the selected agent with explicit runtime settings.

GitHub PR review is implemented by the `nyanpasu-github-reviewer` plugin, not by the core package. Shared GitHub helpers live in `nyanpasu-github` so GitHub-facing plugins can reuse repo config, workspace refs, webhook signatures, and agent task helpers without coupling those features to the core runtime.

See the [dependency index](DEPENDENCIES/index.md) for required and optional tools, agent skills, prerequisites, and installation instructions.

## Core Responsibilities

- Async task execution with per-context serialization and bounded concurrency.
- Context workspace management. By default, one `context_key` owns one reusable Git worktree that shares the base repository's objects and is reset to the task revision before each run. Independent-design reference snapshots retain their history isolation.
- Terminal subtasks archive their backend sessions and remove their workspaces promptly, retaining task records, frozen results, and copied artifacts. Waiting and interrupted subtasks retain their workspaces for recovery; startup retries unfinished cleanup.
- Optional event snapshots for plugins that explicitly need per-event isolation.
- Persistent task, thread, and context state.
- Tasks can run on Codex, Claude Code, or [Google Antigravity CLI](DEPENDENCIES/agy.md) (`agy`).
- Plugin lifecycle hooks, HTTP router registration, and post-process hooks.
- Runtime safety defaults: automatic permission review for both Codex (`approvals_reviewer = "auto_review"`) and Claude Code (`permission_mode = "auto"`). Codex also defaults to `sandbox = "workspace-write"` and `approval_policy = "on-request"`.

Anything domain-specific belongs in a plugin. GitHub event parsing, polling, `gh-llm` prompts, review submission, and PR creation live under `packages/`. Reusable GitHub primitives live in `packages/nyanpasu-github`; the core package remains GitHub-agnostic.

When a context closes, the runtime calls each backend's session cleanup hook for all its native sessions, including earlier sessions from backend switches, before removing its workspace. Codex uses its native archive RPC and Dashboard history remains readable afterward; Claude Code and Antigravity retain their local conversations without an archive operation. Each one-shot memory session is archived as soon as its model call returns, before the next evidence chunk or summary retry starts. A failed memory job also cleans up any remaining sessions; an interrupted call retains its session for recovery. Ordinary completed turns keep their session available for the next task in the same context.

## Configuration

Nyanpasu reads `$NYANPASU_HOME/config.toml`, with `NYANPASU_HOME` defaulting to `~/.nyanpasu`. State, logs, managed workspaces, and Nyanpasu memory live below the same directory; native CLI data stays in the service account’s native home. `state_dir` is not a TOML option.

Backends have names and separate process settings, model defaults, and adapter options. Tasks select a backend independently, so different drivers can run in the same service. Plugin activation lives under `plugins.enabled`, with plugin configuration under `plugins.settings.<id>`.

```toml
[backends.codex]
driver = "codex"

[backends.codex.defaults]
model = "your-codex-model"
reasoning = "high"

[backends.claude]
driver = "claude-code"

[backends.claude.process]
pass_env = ["ANTHROPIC_API_KEY", "NYANPASU_GITHUB_TOKEN"]

[backends.claude.defaults]
model = "your-review-model"
reasoning = "medium"

[backends.agy]
driver = "agy"

[tasks.defaults.execution]
backend = "codex"

[tasks.kinds."github_reviewer.review".execution]
backend = "claude"

[tasks.kinds.memory_extraction.execution]
backend = "codex"
model = "gpt-6-luna"
reasoning = "medium"

[tasks.kinds.memory_consolidation.execution]
backend = "codex"
model = "gpt-6.1-terra"
reasoning = "medium"

[tasks.kinds.memory_reviewer.execution]
backend = "codex"
model = "gpt-6-luna"
reasoning = "low"

[plugins]
enabled = ["github_reviewer"]

[integrations.github]
token_env = "NYANPASU_GITHUB_TOKEN"

[plugins.settings.github_reviewer]
github_login = "your-github-login"

[plugins.settings.github_reviewer.repos."owner/repo"]
local_path = "/path/to/repo"
base_branches = ["main"]
```

The [complete example](examples/config.toml) lists backend options, native homes, task kinds, and memory settings. `process.command` is an argument array run without a shell; setting it replaces the driver's entire default command. `process.pass_env` forwards named service variables, while `process.env` overrides them and accepts either literal strings or commands such as `GH_TOKEN = { cmd = ["gh", "auth", "token"] }`.

Environment overrides use `NYANPASU__SECTION__FIELD`, for example `NYANPASU__TASKS__DEFAULTS__EXECUTION__BACKEND=claude`. Values use TOML syntax; arrays must be TOML arrays, and strings that look like numbers or booleans must be quoted. Child-process environment names keep their spelling, as in `NYANPASU__BACKENDS__CODEX__PROCESS__ENV__GH_PROMPT_DISABLED='"1"'`.

Nyanpasu includes its service identity and behavior in the default task instructions. Each CLI discovers project rules and skills in its own environment. Repository rules come from the task workspace and can change with the checked-out revision. See [Claude Code](DEPENDENCIES/claude-code.md) for its project file selection.

When upgrading, remove `instruction_docs` from plugin and repository settings. Nyanpasu no longer reads those files. Keep trusted service policy in the plugin's `developer_instructions` and project conventions in the CLI's native files. Existing conversations keep their history.

Integration credentials under `integrations.github` serve plugin-side API calls. Agent-side GitHub commands also need credentials in the selected backend's `process.env` or `process.pass_env`.

## Runtime configuration

At admission, the service resolves and records a task's backend, model, reasoning, and timeout. Each execution field uses the first applicable value from the request override, `tasks.kinds.<kind>.execution`, `tasks.defaults.execution`, and the selected backend's `defaults`. An unset model or reasoning leaves the choice to the native CLI. A backend switch excludes model/reasoning settings belonging to other backend names. Kind-specific `limits.turn_timeout_seconds` overrides the task default, which is 3600 seconds. A child resolves its own kind and overrides independently.

Queued and interrupted tasks retain their admitted target across configuration changes and resume their original native session and workspace. Newly admitted work uses the new settings. After an unclean exit, recovery waits for any remaining context lease to expire. Completed and failed tasks are not retried, and tasks from disabled plugins remain queued.

Before marking a task failed, Codex `serverOverloaded` errors receive up to five retries after approximately 1, 2, 4, 8, and 15 minutes, with up to 20% additional jitter. The task remains `waiting` during backoff and releases its execution slot while retaining its context lease, native conversation, workspace, and existing children. Retry counts and deadlines survive restarts and appear as `retry_count` and `retry_at` in `/tasks` and `/api/dashboard`. Cleanup cancels pending retries. Authentication errors, exhausted usage limits, and other failures retain their normal failure behavior.

```bash
uv run nyanpasu explain-target --kind github_reviewer.review
uv run nyanpasu run-task task.json --target codex/your-model:high
uv run nyanpasu run-task task.json --target agy
```

The Runtime page shows configured backends, task-kind routing, and the source of each selected field. Configured intent is not proof of the model actually used after provider fallback. Claude's optional `backends.<name>.options.fallback_models` accepts up to three model names or `{ model = "your-backup-model", reasoning = "medium" }` entries; omitted fallback reasoning inherits the task's setting.

### Native session homes

Workers use the service account's native `HOME`, configuration, credentials, skills, plugins, and caches. `backends.<name>.process.env` can set `CODEX_HOME` or `CLAUDE_CONFIG_DIR` when the CLI uses a custom configuration directory. Nyanpasu does not copy configuration or create per-context homes. Sessions retain separate thread IDs, managed workspaces, and Nyanpasu memory audiences.

Nyanpasu disables native automatic memory for Codex and Claude Code workers. Codex threads are marked as excluded from native memory generation; normal interactive CLI settings remain unchanged. Service administrative environment variables are filtered from workers. Backend processes run directly with the service user's filesystem access and the native CLI's configured permissions.

When upgrading from separate context homes, stop the service and merge their native session histories into the selected CLI directories before restarting. Preserve Codex rollout files and its SQLite thread/history records together, including compressed rollouts. Remove the obsolete `backends.<name>.home` configuration blocks. State schema 4 removes the old session-to-home index; it does not migrate native CLI files.

## Background memory

The `nyanpasu-memory` runtime plugin owns the on-disk corpus, recall tools, context injection and background extraction. Each agent loads its own plugin instance. The service schedules its jobs and enforces task access. This release reads only version 3 manifests. Migrate existing accounts offline before starting it.

Background memory scans completed root tasks with a contribution audience every 60 seconds and waits until their context has been idle for 5 minutes, with no queued, running, or waiting task. These intervals are configurable with `memory.sweep_interval_seconds` and `memory.idle_after_seconds`. Completed task records and extraction receipts are the durable backlog, so a restart retains work that has not yet been processed; an explicit `memory-rebuild` bypasses the idle window.

`memory_extraction` maintains one detailed Markdown account per audience, context, and context generation. It combines consecutive small contributions into bounded evidence batches, preserving each task's scope and chronology, and updates the existing account with useful new knowledge. Large contributions retain stable chunks for interrupted-work recovery. Extraction receipts advance only with a committed batch and prevent repeated processing. Task and native evidence references accumulate with the account, while original history remains available through tasks and transcripts.

The extraction schema and storage enforce `memory.source_body_max_chars`, which defaults to 16,000 characters. The extraction prompt uses `memory.source_body_target_chars`, which defaults to 75% of the hard limit (12,000 characters with the default limit). Set either in `config.toml`. The account prioritizes knowledge that can improve future decisions: substantive human feedback, corrected assumptions, concrete methods, design rationale, and verified failure modes, with their reasons, conditions, and sources. Routine requests, approvals, completion status, hashes, and dashboard bookkeeping do not merit retention on their own. Failed or unfinished work remains useful when future action depends on it; a session with nothing useful to retain may have an empty account. Human feedback retains its attribution and scope rather than becoming an unsupported technical fact or global preference.

`memory_consolidation` turns each complete account into independently searchable knowledge. A point contains one subject, its conclusion and conditions, bilingual topics, symbols, paths and a target audience. The service assigns IDs and source references. It atomically publishes up to 16 points per source revision. The domain manifest in `memory/<domain hash>/manifest.json` selects immutable Markdown accounts and JSON knowledge objects. A change to the account title, body or topics immediately excludes the old knowledge from recall. Advancing processing receipts alone preserves the knowledge. Withdrawing a source clears its points.

Set `memory.language` to choose the language for new accounts and knowledge. It defaults to `en`. Original names, URLs, paths and identifiers stay intact. Task kinds provide stable roles across model changes. For example, a Codenip router can read project facts and lessons addressed to its own role while its individual rule workers run without memory.

```toml
[memory]
language = "zh-CN"

[memory.agents."github_reviewer.codenip"]
read = ["project", "self"]
focus = "counterexample exception 反例 误判 适用条件"
max_tokens = 300
```

A new native session receives one short summary from complete entries, along with its role and task control instructions. Follow-ups, retries and restarts that resume the same thread skip automatic recall and reuse its original context. A fresh thread, including a backend switch, gets a new selection. Use `memory.search` and `memory.read` for newer evidence when authorized. Task control credentials still rotate on each turn.

During initial selection, the service filters by authorized domains, role, context generation and freshness before computing BM25. The current context comes first, followed by explicitly related contexts and then topic matches. Symbol, topic, subject, path and body weights are 6, 5, 4, 3 and 1. A matching role or focus boosts the score of an eligible match by 50%. Repeated conclusions share a single block with up to three source IDs. Unrelated knowledge never fills spare space.

The default profile reads project and self with a budget of 800 estimated tokens. The portable estimate allows three UTF-8 bytes per token up to 8 KiB total, counting the wrapper and JSON escaping. Entries that do not fit are skipped whole. Set `max_tokens = 0` to disable automatic injection or `read = []` to disable both injection and tools. Role targeting governs conclusions. Access to underlying evidence is governed by the task's domain permissions.

Plugins may supply `metadata.memory_query` as a string for topic matching instead of the task prompt, and `metadata.memory_related_contexts` as a list of explicitly related context keys. Topic matching excludes generic words and terms from the current context key to avoid treating shared repository identifiers as relevant topics. These hints affect selection only and cannot widen `read_domains`.

The GitHub reviewer uses the PR branch and trigger bodies. For code reviews it also uses changed paths and identifiers from the pinned diff. The Codenip coordinator queries only its assignment and scoped changes. The catalog and PR description stay out of that query. Individual rule workers and independent-design children receive no memory. Child tasks can inherit read access only.

Tasks can follow knowledge references with `memory.describe`, `memory.search` (`query`, optional `topics` and `limit`), and `memory.read` (`source_id`). They have no memory write tools. Topics organize retrieval, while task capabilities determine access: `read_domains` selects readable audiences and `write_domain` selects the background contribution audience. Generic tasks default to no memory, and reviewer independent-design children disable it. GitHub tasks normally read `public` plus `shared:github:<owner/repo>` and contribute only to the latter. Repository memory settings can override these audiences; non-public audiences require `server.token`.

`memory.search` uses BM25 over context keys, titles, topics, and source bodies after applying audience and topic filters. Queries match any term prefix, including snake_case components and Chinese character pairs; use specific terms to improve ranking. An exact context key or historical task ID directly locates its account. Empty queries list authorized sources. Search results include an excerpt of at most 800 characters plus identity, title, topics, and revision; `memory.read` returns the full account, original URLs, and contributing task IDs. Internal native trace references remain stored for auditing and are returned only with `include_trace: true`; the default response reports their omitted count. Retrieval is lexical, so it does not infer synonyms or translate queries. Source search and automatic selection compute rankings from current records without a separate persistent index.

The Dashboard's **Memory → Knowledge** view searches across subjects, conclusions, PR contexts, topics, symbols, paths and IDs. Filter by domain and role, then open a supporting source to inspect the full account and its task and native evidence references. **Sources** includes published accounts without knowledge. **Inspect task memory** limits browsing to that task's access. **Injections** preserves the exact text, selected revisions, reasons and byte count at the time of injection. Resumed turns have no new receipt. Older per-turn records remain available.

**Memory → Reviewers** shows the review checks learned for each GitHub login and repository. Search by reviewer, symbol, path or PR. Each check lists its applicable conditions, original comments and distinct PR count. Open **Recent injections** to inspect up to 20 turns that received it. The recorded prompt shows the exact historical version, even if the check has since changed.

The background task `memory_reviewer` uses `memory.language` and its own execution policy. It reads attributed review bodies and inline comments from the domain’s participation index. Self-reviews, recognized automation and empty approvals do not establish a preference. The model cites numbered observations. The service resolves those numbers to original URLs, counts each PR once, and stores up to 12 checks per reviewer in the domain’s `reviewers/` directory.

Each batch updates only the checks it names. An empty update preserves all checks. Revisions reuse the existing subject, and each change must cite new feedback. When all 12 slots are occupied, an addition requires an explicit retirement to make room. Editing or removing indexed evidence invalidates the affected profile until it is rebuilt.

All three jobs use the normal task queue and backend routing. Configure `tasks.kinds.memory_extraction`, `tasks.kinds.memory_consolidation` and `tasks.kinds.memory_reviewer` independently. An omitted kind inherits normal task defaults. The [complete example](examples/config.toml) gives them a separate backend with model credentials. `memory.enabled = false` disables all memory use; `memory.consolidate = false` disables production while retaining reads. `memory.max_results_per_search` sets the default and maximum result count from 1 to 100.

Retry failed maintenance for a completed source task with:

```bash
uv run nyanpasu memory-rebuild SOURCE_TASK_ID
```

The command waits for publication, reuses a completed extraction checkpoint when available, and exits unsuccessfully on failure. Maintenance status, errors, and native history remain visible as ordinary Dashboard tasks.

Upgrades combine existing task accounts for the same audience, context, and generation in order, preserving their contents and keeping old source IDs readable as references to the combined account. Migrated accounts and accounts that exceed a newly lowered limit are compacted on their next extraction update. Existing summaries become stale when their source revisions change; background consolidation or the following command refreshes them:

```bash
uv run nyanpasu memory-rebuild --all
```

This rebuilds summaries from existing accounts without re-reading native history. To apply new extraction policies to original evidence, use:

```bash
uv run nyanpasu memory-rebuild SOURCE_TASK_ID --fresh
uv run nyanpasu memory-rebuild --all --fresh
```

Fresh rebuilding replays completed root contributions in the same audience, context, and generation through the selected source task. `--all --fresh` selects the latest completed source in each idle context with native turns, including contexts that have no existing memory. It does not reconstruct legacy accounts without original task evidence. Each rebuild stages its account and knowledge separately under `memory-rebuilds/`; live memory changes only after both succeed, through one manifest commit. Concurrent changes reject publication. A failed rebuild preserves the previous account and knowledge; unfinished jobs can recover their staged checkpoints after a service restart.

Plugins can provide `memory_policies`, a mapping from task kind to `MemoryPolicy(extraction=..., summary=..., audiences=...)`, or a callable returning that mapping from validated plugin configuration and the runtime configuration. The reviewer includes its configured Agent GitHub login to distinguish automation using ordinary `User` accounts from human feedback. The runtime registers enabled plugins' policies before recovery; the rebuild CLI registers the same policies without starting pollers or external integrations. Selection uses both the source plugin ID and task kind. Unregistered types use the default policy. Batches split at policy boundaries, and a job rejects recovery if its policy changed. Policy changes require `--fresh` to replace completed historical extraction receipts.

The memory plugin indexes observed review participation from incoming GitHub review events, including unsolicited reviews after the agent has finished. `memory.participants` takes a repository and a technical question or path and returns matching accounts with the original contribution, date and link. Reviews count regardless of who requested them. An approval without comment establishes participation only. Use a fresh extraction to backfill retained PR history.

Common extraction rules discard recurring instructions, tool guides, workflow, and routine status, distinguish human opinions from verified facts and agent claims, and prohibit treating recalled memory as new evidence. An optional async `MemoryPolicy.evidence_provider(task, cutoff)` collects plugin-owned source evidence once at the latest contribution in a batch; it cannot change memory audiences. The reviewer fetches original review/inline/comment bodies, excludes its configured Agent account and GitHub Bot accounts, and omits feedback created or edited after source completion. API failures preserve existing memory rather than silently omitting feedback. This recovers advice that an earlier serving agent never fetched in full.

The reviewer policy retains attributed human GitHub feedback and each PR's core behavior, design rationale, constraints, and technical retrieval terms. Review summaries lead with the technical change; no-op follow-ups preserve that substance. The PR maker policy retains requirements, implemented behavior, and design decisions instead of Git/publication operations. Frozen managed subtask results are included as agent reports within the parent account, rather than producing separate child memories.

## Run

For direct Uvicorn use, load the application factory with `uvicorn nyanpasu.web:app_from_env --factory`.

Create `$NYANPASU_HOME/config.toml` from `examples/config.toml`, then start the agent service:

```bash
export NYANPASU_HOME="$HOME/.nyanpasu"
uv run nyanpasu serve
```

Inspect runtime state:

```bash
uv run nyanpasu status
curl http://127.0.0.1:8765/tasks
curl http://127.0.0.1:8765/contexts
```

Open the dashboard to read session transcripts, inspect tool input/output and failures, search native conversation history, and follow related tasks:

```text
http://127.0.0.1:8765/dashboard
```

To allow remote access, set a random bearer token and the listening address:

```toml
[server]
host = "0.0.0.0"
port = 8765
token = "replace-with-a-random-token"
```

Generate a token with `uv run python -c 'import secrets; print(secrets.token_urlsafe(32))'`.
Alternatively, set `NYANPASU__SERVER__TOKEN` in the service environment; it overrides `server.token`.
An empty token is rejected. Omitting both settings keeps local unauthenticated access available.
Restart the service after changing the token or listening address. Use HTTPS through a reverse
proxy when accessing the service over an untrusted network.

The Dashboard asks for the token and stores it only in browser local storage. **Sign out** removes
it and clears the displayed data. All `/api/*`, `/tasks`, `/contexts`, and plugin routes require
`Authorization: Bearer <token>` when configured, including exports and content downloads. Tokens
are never accepted in query strings. `/dashboard`, its static assets, and `/health` remain public.
For example, `curl -H "Authorization: Bearer $NYANPASU__SERVER__TOKEN" http://127.0.0.1:8765/tasks`.

Plugin routers inherit this authentication by default. A plugin with its own authentication may
register a router with `require_auth=False`. The GitHub reviewer does this only when
`webhook_secret` is configured, so GitHub deliveries use their HMAC signature instead of the
Dashboard token. Without a webhook secret, that endpoint requires the server token too.

Each backend owns its native conversation history. Nyanpasu stores scheduling metadata and session references; the Dashboard reads native messages, reasoning, tool calls, edits, and results without maintaining another conversation database. Session details identify the backend and native session ID. Historical conversations remain readable after changing backends while their runtime and history files remain available.

**Sessions → Profile** shows one row per native session. Reused sessions have multiple task segments on that row. Tasks without a session keep separate rows. Choose **All rounds** or a specific round and click a segment for queue, setup, running, child wait and retry details. Failed tasks have red endpoints and an error summary. **Inspect latest failure** opens the affected round even after a later success.

**Events** links triggers, merged inputs and acknowledged live steering to colored admission ticks. Hover a tick or table row to see the event and its timing relative to the backend turn starts. A numbered block groups nearby events. Click to zoom in or cycle through coincident events. Scroll vertically anywhere on the chart to browse rows. Over the time axis, scroll horizontally to pan, pinch or hold Ctrl while scrolling to zoom at the pointer, or drag to zoom into a range. Drag the overview window to pan and choose **Fit** to reset.

**Launch** marks a subtask's admission on its parent's row. Hover to trace the child and see its queue and first-turn delays. Click a grouped launch to zoom. Amber **Wait** ranges show the scheduler's wait for all or any of the listed children. Short waits have a pause marker. Hover or select a wait to highlight its children and see which finished before or during it. Return arrows mark completions during that wait. Turn details separate the end of the wait from the next model turn.

Hatched idle regions mark intervals without open tasks. Hover to see the time until the next input, observation and admission when those timestamps are available. **Time in tasks** counts overlapping intervals once and excludes idle periods. **Subtask overlap** and **Peak open subtasks** include queued and waiting children. **Run overlap** measures time when at least two streams were running, including parents, tools and backend delays. It excludes setup, queues and waits.

**Tokens** counts input (including cached reads) plus output. The chart groups calls by recorded timestamp and updates with zoom. The summary and stream totals cover the chosen rounds. Hover for cache reads, writes and estimated API cost. Estimates use the same rates as Runtime and may differ from subscription quota consumption. Missing usage appears as a dash and partial totals carry an asterisk. Codex and Antigravity records with a turn ID match that turn directly. For records without one, the profile uses the native session and turn time window.

The scheduler records transitions in the same SQLite transaction as each status change. Earlier intervals appear as unknown when only the task lifetime and turn starts are available. The profile works without native conversation logs.

The session list shows root sessions by default; enable **Show subtask sessions** to include children. Each session has **Conversation**, **Prompts**, **Session details**, **Profile**, and **Sub tasks** tabs. Switching tabs preserves reading position, search input, and expanded task groups; the selected tab can be bookmarked. Subtask cards use consistent colors for independent design, module review, and test audit, with text labels and separate status indicators. They include nested children, waiting relationships, result summaries, and downloadable evidence. Open a child conversation and use **Back to parent session** to return to your reading position.

**Prompts** shows recorded system and developer instructions, their byte counts, full text, and links into the conversation. Codex instructions come directly from its native rollout; Nyanpasu does not copy them into its database. For Antigravity and Claude Code, Nyanpasu records the effective service and plugin instructions, task controls and recalled memory. The timeline shows the initial system block. Native resume reuses the session without adding a new block to history. The CLI's own system prompt is excluded. Earlier turns without a receipt are not reconstructed from current configuration. Instructions share the transcript's search, content downloads, export, and credential redaction.

**Runtime** opens on **Usage**. It shows calls, tokens and estimated API costs for Nyanpasu tasks only. An asterisk marks a partial estimate. The call counts below the estimate show exactly how many calls could be priced. See [Antigravity pricing](DEPENDENCIES/agy.md#estimated-cost) for how compaction is counted.

**Usage** shows the last saved snapshot on entry, including after a service restart. It refreshes in the background after a restart or when the snapshot is at least 30 seconds old. **Refresh** requests an immediate update. The first visit without a cache reads the full history.

The service keeps the snapshot, per-session usage counters, response identifiers and read positions in `$NYANPASU_HOME/model-usage.sqlite3`. The cache excludes conversation text. Updates check task bindings and file metadata, read new complete JSONL records, and update sessions affected by changes or rolling time boundaries. Replaced files and changed compressed archives are read again. Removing the cache while the service is stopped forces a rebuild.

**Backends** shows CPU usage, RAM (RSS) and process counts, including child processes across concurrent instances and history readers. Expand a backend to see each instance's PID and resource usage. CPU is sampled between refreshes, with 100% representing one core. The first observation shows **Sampling…**. RSS is summed across processes and can count shared memory more than once. **Policies** shows execution targets for new tasks. **Diagnostics** lets you filter recent logs by backend and level.

The dashboard frontend is built with Vite+ and managed with pnpm. Use the pnpm
version pinned in `package.json`. During development, use:

```bash
pnpm install --frozen-lockfile
pnpm run dev
```

With `uv run nyanpasu serve` running in another terminal, open
`http://localhost:5173/dashboard/assets/`. The development server reloads frontend
changes and proxies `/api` requests to the backend at `127.0.0.1:8765`.

Check, test, and build the dashboard with:

```bash
pnpm run types
pnpm run check
pnpm run test
pnpm run build
```

Run `pnpm run fmt` to format the frontend, browser tests, and helper scripts, or `just fmt` to also format Python and Markdown. `just ci-fmt-check` checks the same formatting scope without changing files.

After `uv sync --dev`, `pnpm run types` regenerates the transcript TypeScript contract from the Python models. To run browser interaction tests with an isolated fixture server:

```bash
pnpm exec playwright install --with-deps chromium
pnpm run test:browser
```

Generated files in `src/nyanpasu/dashboard_static/` are ignored by Git. For the
backend-served `/dashboard` page, run `pnpm run build` before starting the service.
The development server serves frontend source directly and does not need these
generated files. To build Python distributions with the Dashboard included, run
`just build`, or run `pnpm run build` followed by `uv build`.

The GitHub reviewer plugin mounts its webhook at:

```text
POST /plugins/github-reviewer/webhook
```

The plugin can also start its poller during plugin setup. GitHub reviewer polling combines repository events, PR state polling, and PR timeline polling into one event journal: the first poll records current cursors and PR snapshots without handling older work, later polls process matching events after those cursors, and already admitted logical events are skipped across webhooks and polling. `poll_max_events_per_cycle = 0` means dispatch every matching journal event in the poll window; set it to a positive number only when you intentionally want a per-cycle cap.

The reviewer updates a named PR dashboard through `review-dashboard`. It submits changed fields and the service applies them with `gh-slate`, preserving earlier findings and thread links. See the [review dashboard workflow](packages/nyanpasu-github-reviewer/README.md#review-dashboard) for setup and update rules.

The GitHub PR maker plugin mounts:

```text
POST /plugins/github-pr-maker/tasks
GET /plugins/github-pr-maker/tasks/{task_id}
```

It accepts a repository and task description, builds a concrete PR plan, and asks the selected agent to implement the change, create a branch, commit, push, and open one pull request with `gh pr create` inside the managed worktree. The post-process hook only parses the agent's final `PR: <url>` or `NO_PR: <reason>` marker and records the result. Core still never performs GitHub writes directly.

When `follow_up_enabled = true`, PR maker records PRs it created and polls only those PRs for actionable follow-up signals. A follow-up task reuses the original task context key and PR branch workspace, so the agent keeps the same session while the backend stays the same, and the core runtime serializes work for that PR. Follow-up tasks ask the agent to commit and push to the existing PR branch instead of opening a second PR.

## Plugin Contract

A plugin exposes a `NyanpasuPlugin` through the `nyanpasu.plugins` entry point group.

```python
class MyPlugin:
    id = "my_plugin"
    config_model = MyPluginConfig

    async def setup(self, runtime, config):
        runtime.add_router(router, prefix="/plugins/my-plugin")
        runtime.add_post_process_hook(self.id, self.after_task)
        await runtime.submit(task)

    async def shutdown(self): ...
```

Plugins send work to the core by creating `AgentTask`:

```python
AgentTask(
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

Core executes the task and calls post-process hooks registered for `metadata["plugin_id"]`.

Nyanpasu combines the built-in service instructions with the plugin's `developer_instructions`. Use `prompt` for the current request and changing facts. The backend handles native project files and skills. The Dashboard’s **Prompts** tab shows how each backend records task instructions.

Plugins that need current external state before execution can register `runtime.add_task_preparer(self.id, self.prepare_task)`. The async preparer receives `(task, coalesced_tasks, context)` after the context lease is acquired, and returns a task with the current workspace, instructions, and message. Keep the task ID and context key unchanged; return an ignored task when the work is no longer applicable.

Task merging is opt-in with a `coalesce_key` and requires a registered preparer. Compatible queued tasks with the same key, plugin, context, execution target, and memory audience can merge within `runtime.coalesce_window_seconds`. An incoming task with `coalesce_until_started = true` can also merge into a compatible task that has been queued longer. The preparer owns the domain-specific merge. Ordinary tasks remain separate. Recording and merging happen in one transaction. The window does not delay task execution.

For active Codex and Antigravity ACP turns, plugins can set a matching `steer_key` and register `runtime.add_task_preparer(self.id, self.prepare_task, steer=self.render_update)`. The synchronous renderer receives the active task and a tuple of incoming tasks. Return a short update or an empty string for requests already covered. At turn start the runtime also checks the next queued batch, including events received during preparation or a child wait. Every event must match the active scope, task kind, plugin, execution target and memory audience. Incompatible batches and rejected updates stay queued.

By default, the task uses `workspace_policy = "context"`: Nyanpasu resets the context workspace to `workspace.revision` or `workspace.ref`, runs the selected backend there, and keeps that workspace for the next event in the same context. Plugins can opt into `workspace_policy = "event_snapshot"` only when they need a disposable per-event workspace.

### Managed subtasks and independent review

An agent can create, inspect, await, cancel and complete owned subtasks using the task control command. The command stays the same across turns. Each backend process receives a private `NYANPASU_CONTROL_FILE` path that expires when its turn ends. Allow the CLI’s shell to inherit this variable. Closing a context stops and reclaims its descendants. Frozen evidence remains available from task details in the Dashboard.

Each service instance applies two limits across all backends.

- `runtime.concurrency` (default 4) limits root task trees. Descendants share the root slot, including while the parent waits.
- `runtime.turn_concurrency` (default 32) limits simultaneous turns across roots, nested subtasks and background memory jobs. A turn holds a slot from workspace preparation through finalization. Tasks release the slot while waiting for children or a retry.

The parent receives the child's task ID, request key, kind, pinned revision when available, and terminal status with its frozen result or error. Use `inspect` to list descendants, or pass a `task_id` for its result and available input keys. To verify an assignment, request specific fields such as `{"task_id":"…","input_keys":["review_scope"]}`.

Use `followup` with a finished direct child's `task_id`, a new `request_key` and a `message` to continue its original native conversation. Await the returned run ID for the new answer. Any earlier ID for that child addresses its latest round. Repeating the same request key and message for the same target returns the existing run. Each round keeps its own result and artifacts. The service recreates the workspace at the original revision, so save any files needed later as completion artifacts. A child must have a saved native session and, for a repository workspace, a recorded revision. A new round uses the current settings for that task kind and retains the original explicit execution overrides. Continuing the session requires the same backend.

`create` returns immediately; the parent can continue independent work. `await` registers a wait with `mode: "any"` or `"all"` (default), then the parent must end its turn. `any` delivers terminal children and leaves the others running. Child `complete` freezes evidence; ending the child turn makes the task terminal. Failures and cancellations are delivered with their status, never as successful checks. At parent turn end the runtime also catches unconsumed direct children, including those already finished. Delivery is acknowledged atomically with a successful parent turn; an interrupted receiving turn gets the evidence again after restart. This is at-least-once delivery, so verify completed actions before repeating side effects.

Task actions are registered as `ToolSpec` definitions containing their description, Pydantic input model, handler and availability predicate. The runtime lists available actions from these definitions and checks the same predicate before validating and executing a request. `complete` is available only to children; memory actions require enabled memory and authorized read domains. Plugins register their tools through `runtime.add_task_control_tools(plugin_id, tools)`, and only tasks belonging to that plugin receive them. The reviewer exposes its scope, publication verification and CI refresh tools only to roots. Descendant ownership and memory source authorization are checked during execution.

The reviewer can read the pinned Git changed-file inventory with `review-inventory`. Managed code-review children receive a unique list of changed paths bounded by the parent assignment and pinned Git range. Children can read related files as context.

The GitHub reviewer prioritizes redundancy and repository conventions, with focused maintenance investigators able to work in parallel. The parent reconciles proposals against existing facilities, applicable rules and required behavior. When a requirements-based comparison is useful, an independent designer works from the pinned merge-base and original requirements, derives minimal responsibilities and reusable base behavior, then builds a failure model. Test review checks detection and maintenance costs. Completion requires supported coverage, without a simplification quota or necessity records. Independent-design children have memory disabled; core execution access controls also apply.

See [the provisional reviewer evaluation cases](evals/reviewer/README.md).
