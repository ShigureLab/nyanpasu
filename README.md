<p align="center">
  <img src="frontend/dashboard/public/logo.png" alt="Nyanpasu logo" width="128" height="128" />
</p>

<h1 align="center">Nyanpasu</h1>

<p align="center">A self-hosted task runner for Codex, Claude Code, and Google Antigravity CLI.</p>

Nyanpasu runs tasks from the CLI or plugins. Its GitHub plugins give each pull request a dedicated Git worktree and agent session, so the agent can pick up where it left off when a new commit or comment arrives. Unrelated tasks can run in parallel.

- [Review pull requests](packages/nyanpasu-github-reviewer/README.md) on new commits, respond to comments, and investigate CI failures.
- [Create pull requests](packages/nyanpasu-github-pr-maker/README.md) from task descriptions and push follow-up changes to the same branch.
- [Inspect sessions](docs/dashboard.md) to see prompts, tool calls, failures, and token usage.

## Quick start

Install [Git](DEPENDENCIES/git.md) and [uv](DEPENDENCIES/uv.md). You can start the local service without a configuration file.

```bash
git clone https://github.com/ShigureLab/nyanpasu.git
cd nyanpasu
uv sync --locked --dev --python 3.14
uv run nyanpasu serve
```

Open [`/health`](http://127.0.0.1:8765/health) and look for `"ok": true`. The service listens on localhost with no plugins enabled by default.

For the optional web UI, [build the frontend](DEPENDENCIES/frontend.md), restart the service, and open the [Dashboard](http://127.0.0.1:8765/dashboard).

### Run a task

Install and sign in to [Codex](DEPENDENCIES/codex.md) (default), [Claude Code](DEPENDENCIES/claude-code.md), or [Google Antigravity CLI](DEPENDENCIES/agy.md). In another terminal, run the [example task](examples/task.json) from the repository root.

```bash
uv run nyanpasu run-task examples/task.json
```

Append `--target claude` or `--target agy` to switch backends. The CLI prints the task status and session IDs. Open **Sessions** in the Dashboard to read the reply.

Each run needs a unique `task_id`. To continue the conversation, copy the example, change `task_id` and `prompt`, and keep the same `context_key` and backend.

## Configuration

Nyanpasu reads `$NYANPASU_HOME/config.toml`, which defaults to `~/.nyanpasu/config.toml`. Use the [configuration guide](docs/configuration.md) and [example file](examples/config.toml) to select backends and enable plugins.

For GitHub automation, install the [required tools and skills](DEPENDENCIES/index.md#installation-order) and [set a server token](docs/configuration.md#authentication). Both GitHub plugins use [shared repository memory](docs/memory.md#access) by default.

## Development

- Run `uv run pytest` for the [Python test suite](DEPENDENCIES/python-development.md).
- [Develop the Dashboard](docs/dashboard.md#development) with live reload and browser tests.
- [Write a plugin](docs/plugins.md) to handle new events or submit tasks.

## License

[MIT](LICENSE)
