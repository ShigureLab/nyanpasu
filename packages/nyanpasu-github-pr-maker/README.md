# nyanpasu-github-pr-maker

GitHub pull request creation plugin for Nyanpasu.

It accepts a task request, prepares a concrete pull request plan, and asks the selected backend to implement the change, commit, push, and create the PR with `gh pr create` in the managed worktree. The post-process hook only records the PR URL or no-op reason reported by the agent.

## Config

```toml
[plugins]
enabled = ["github_pr_maker"]

[plugins.settings.github_pr_maker]
branch_prefix = "nyanpasu"
default_base_branch = "main"
dry_run = false
draft = false
follow_up_enabled = true
follow_up_interval_seconds = 600

[integrations.github]
token_env = "NYANPASU_GITHUB_TOKEN"
git_author_name = "Nyanpasu"
git_author_email = "nyanpasu@example.invalid"

[backends.codex]
driver = "codex"

[backends.codex.process]
pass_env = ["NYANPASU_GITHUB_TOKEN"]

[plugins.settings.github_pr_maker.repos."owner/repo"]
local_path = "/path/to/repo"
github_remote = "git@github.com:owner/repo.git"
base_branches = ["main"]
```

`[integrations.github]` is provided by `nyanpasu-github`, not by the core runtime. `token_env` lets plugin-side `gh` helpers run without relying on global `gh auth`; if no token is configured, they fall back to ambient `gh` authentication state.

PR creation itself is agent-driven: the selected backend runs `git` and `gh` inside the worktree. If you use `token_env`, expose the same variable to Codex with `backends.codex.process.pass_env`. Authentication guidance in session instructions names the configured variable without including its token value. `git_author_*` is optional guidance for commits created by the agent.

The persistent role is defined in [pr-maker.md](src/nyanpasu_github_pr_maker/instructions/pr-maker.md). Nyanpasu combines it with the built-in service instructions, authentication guidance and `extra_prompt`. The selected CLI discovers project conventions in the task workspace.

Use [task routing](../../docs/configuration.md#task-routing) to configure `github_pr_maker.create` and `github_pr_maker.followup` independently under `tasks.kinds`. Each task resolves its own execution target when admitted. Changing the backend starts a fresh native session for the existing context. The default [repository memory](../../docs/memory.md#access) requires a [server token](../../docs/configuration.md#authentication).

## API

```http
POST /plugins/github-pr-maker/tasks
```

```json
{
   "repo": "owner/repo",
   "task": "Implement the requested change and update tests.",
   "base_branch": "main",
   "title": "Implement requested change"
}
```

The response includes a task ID. Use `GET /plugins/github-pr-maker/tasks/{task_id}` to fetch the result after the agent finishes. The endpoint returns 404 until the result is available.

The plugin records one of the following outcomes.

- `published` when the final message contains `PR: https://github.com/.../pull/<number>`.
- `no_changes` when the final message contains `NO_PR: <reason>`.
- `dry_run` when the task was configured as a dry run.
- `failed` when the agent completed but did not report a PR URL or no-op reason.

## Follow-up

When `follow_up_enabled = true`, the plugin records PRs it created and polls them every `follow_up_interval_seconds`. If the PR receives actionable state changes such as new comments, reviews, head updates, or failing checks, it submits a follow-up task with the same Nyanpasu `context_key` and the same PR branch workspace. The core runtime serializes that context, so follow-up work does not fork the native session or write the same worktree concurrently.

Follow-up tasks ask the agent to push new commits to the existing PR branch. They do not open another pull request.

At execution, the plugin refreshes the PR head and checks before preparing the workspace and message. Queued follow-up snapshots can coalesce; PR creation requests stay separate. A resumed session receives current PR and CI facts, while a follow-up without an available session also receives the original task text from the managed PR record. This keeps normal turns short and preserves the task when a session must be recreated.
