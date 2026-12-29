# Dashboard

To serve the Dashboard from a source checkout, [build the frontend](../DEPENDENCIES/frontend.md) before starting Nyanpasu. A distribution that includes the assets can serve them directly.

Start the service with `uv run nyanpasu serve` and open [the Dashboard](http://127.0.0.1:8765/dashboard). If [authentication](configuration.md#authentication) is enabled, sign in with the server token.

## Sessions

Open **Sessions** to search conversation history. The list shows root sessions by default. Enable **Show subtask sessions** to include children. You can bookmark a tab and switch tabs without losing your reading position, search input or expanded task groups.

- **Conversation** shows the backend's messages, reasoning, tool calls, edits and results. Nyanpasu stores scheduling metadata and session references. To read earlier conversations after switching backends, keep the old runtime and its history files available.
- **Prompts** shows recorded system and developer instructions, their byte counts and links into the conversation. It supports the same search, downloads, export and credential redaction as the transcript.
- **Session details** identifies the backend and native session ID.
- **[Profile](#session-profile)** shows when tasks ran, waited or failed.
- **Sub tasks** shows nested children, waiting relationships, result summaries and downloadable evidence. Labels and colors distinguish independent design, module review and test audit from one another. Status indicators are separate. Open a child conversation and use **Back to parent session** to return to your reading position.

### How prompts are recorded

Codex instructions come directly from the native rollout. For Antigravity and Claude Code, Nyanpasu records the effective service and plugin instructions, task controls and recalled memory. The timeline shows the initial system block. Resuming a session reuses that block. The CLI's own system prompt is excluded. Earlier turns without a receipt stay empty.

## Session profile

**Sessions → Profile** shows one row per native session. Reused sessions have multiple task segments on that row. Tasks without a session keep separate rows. Choose **All rounds** or a specific round and click a segment for queue, setup, running, child wait and retry details. Failed tasks have red endpoints and an error summary. **Inspect latest failure** opens the affected round even after a later success.

**Events** links triggers, merged inputs and acknowledged live steering to colored admission ticks. Hover a tick or table row to see the event and its timing relative to the backend turn starts. A numbered block groups nearby events. Click to zoom in or cycle through coincident events.

Drag across the timeline to see the duration in the upper-right corner of the selection. Release to zoom in.

Scroll vertically anywhere on the chart to browse rows. To pan, scroll horizontally over the time axis or drag the overview window. To zoom at the pointer, pinch or hold Ctrl while scrolling. Choose **Fit** to reset.

**Launch** marks a subtask's admission on its parent's row. Hover to trace the child and see its queue and first-turn delays. Click a grouped launch to zoom. Amber **Wait** ranges show the scheduler's wait for all or any of the listed children. Short waits have a pause marker. Hover or select a wait to highlight its children and see which finished before or during it. Return arrows mark completions during that wait. Turn details separate the end of the wait from the next model turn.

Hatched idle regions mark intervals without open tasks. Hover to see the time until the next input, observation and admission when those timestamps are available. **Time in tasks** counts overlapping intervals once and excludes idle periods. **Subtask overlap** and **Peak open subtasks** include queued and waiting children. **Run overlap** measures time when at least two streams were running, including parents, tools and backend delays. It excludes setup, queues and waits.

**Tokens** counts input (including cached reads) plus output. The chart groups calls by recorded timestamp and updates with zoom. The summary and stream totals cover the chosen rounds. Hover for cache reads, writes and estimated API cost. Estimates use the same rates as Runtime and may differ from subscription quota consumption. Missing usage appears as a dash and partial totals carry an asterisk. Codex and Antigravity records with a turn ID match that turn directly. For records without one, the profile uses the native session and turn time window.

The scheduler records transitions in the same SQLite transaction as each status change. Earlier intervals appear as unknown when only the task lifetime and turn starts are available. The profile works without native conversation logs.

## Runtime and usage

**Runtime** opens on **Usage**. It shows calls, tokens and estimated API costs for Nyanpasu tasks only. An asterisk marks a partial estimate. The call counts below the estimate show exactly how many calls could be priced. See [Antigravity pricing](../DEPENDENCIES/agy.md#estimated-cost) for how compaction is counted.

**Usage** shows the last saved snapshot on entry, including after a service restart. It refreshes in the background after a restart or when the snapshot is at least 30 seconds old. **Refresh** requests an immediate update. The first visit without a cache reads the full history.

The service keeps the snapshot, per-session usage counters, response identifiers and read positions in `$NYANPASU_HOME/model-usage.sqlite3`. The cache excludes conversation text. Updates check task bindings and file metadata, read new complete JSONL records, and update sessions affected by changes or rolling time boundaries. Replaced files and changed compressed archives are read again. Removing the cache while the service is stopped forces a rebuild.

**Backends** shows CPU usage, RAM (RSS) and process counts, including child processes across concurrent instances and history readers. Expand a backend to see each instance's PID and resource usage. CPU is sampled between refreshes, with 100% representing one core. The first observation shows **Sampling…**. RSS is summed across processes and can count shared memory more than once.

**Policies** shows [execution targets](configuration.md#task-routing) for new tasks. **Diagnostics** lets you filter recent logs by backend and level.

## Memory

See [Inspect memory](memory.md#inspect-memory) to find the sources behind a conclusion or check what a session received.

## Development

Install [Node.js](../DEPENDENCIES/nodejs.md) and the [pnpm](../DEPENDENCIES/pnpm.md) version pinned in [package.json](../package.json). To work on the frontend with live reload, start the Vite+ development server.

```bash
pnpm install --frozen-lockfile
pnpm run dev
```

With `uv run nyanpasu serve` running in another terminal, open
`http://localhost:5173/dashboard/assets/`. The development server reloads frontend
changes and proxies `/api` requests to the backend at `127.0.0.1:8765`.

### Checks and builds

```bash
pnpm run types
pnpm run check
pnpm run test
pnpm run build
```

Run `pnpm run fmt` to format the frontend, browser tests, and helper scripts, or `just fmt` to also format Python and Markdown. `just ci-fmt-check` checks the same formatting scope without changing files.

After `uv sync --dev`, `pnpm run types` regenerates the transcript TypeScript contract from the Python models. The [browser interaction tests](../DEPENDENCIES/playwright.md) use an isolated fixture server.

```bash
pnpm exec playwright install --with-deps chromium
pnpm run test:browser
```

Git ignores the generated files in `src/nyanpasu/dashboard_static/`. The development server serves frontend source directly. To include the Dashboard in Python distributions, run `just build` or run `pnpm run build` followed by `uv build`.
