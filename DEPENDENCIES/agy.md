# Google Antigravity CLI

Required for backends with `driver = "agy"`. [Install Antigravity CLI](https://antigravity.google/docs/install/?tab=cli) as the service user. For a remote machine, run `agy login --no-browser` and complete the sign-in in your browser. Verify the account in the environment that runs Nyanpasu.

```bash
agy --version
agy login --status
agy acp --help
agy models
```

Ordinary tasks use the [Agent Client Protocol server](https://antigravity.google/docs/cli/acp/) over stdio. Nyanpasu opens a session with `session/new` or resumes its exact ID with `session/resume`. Each turn owns a subprocess. The native session survives service restarts. Tasks requiring JSON Schema use [headless mode](https://antigravity.google/docs/cli/headless/) with `--json-schema` and streaming JSON.

The adapter was tested with CLI 1.5.31. Keep `$HOME/.gemini` persistent. The Dashboard and memory extraction read `brain/<conversation_id>/.system_generated/logs/transcript_full.jsonl` under `$HOME/.gemini/antigravity-cli`.

## Account quota and estimated cost

**Runtime → Antigravity quota** shows the remaining five-hour and weekly limits for each model group, including reset times when available. These limits cover the entire signed-in account across clients. The Dashboard requests [`agy usage --json`](https://antigravity.google/docs/cli/commands/usage/) separately from task usage. The service caches each result for one minute and shares a single query across backends with identical process settings. Gemini API key users can check their usage in Google AI Studio.

**Model usage** estimates the USD equivalent of recorded Gemini 4 Carbon, Neon and Hydrogen calls using [Gemini Standard API rates](https://aistudio.google.com/docs/pricing). The estimate includes cache reads and thinking tokens. Models without a matching rate remain unpriced. Subscription quota comes directly from the CLI and is independent of these estimates.

## Configuration

Add the following entry if your configuration lists backends explicitly. See [examples/config.toml](../examples/config.toml) for process and model settings.

```toml
[backends.agy]
driver = "agy"

# If the service PATH excludes the install directory, specify the executable.
# [backends.agy.process]
# command = ["~/.local/bin/agy"]
```

Use `uv run nyanpasu explain-target --backend agy` to check routing. Select `--target agy` for one task or set `backend = "agy"` in a task kind's execution settings. Model and reasoning overrides set the [ACP options](https://antigravity.google/docs/ide/extensions/acp/) `model` and `thought_level`, or `--model` and `--effort` in headless mode. Omit them to use native defaults.

## Unattended tasks

Configure the CLI's [native permissions](https://antigravity.google/docs/learn/permissions-and-unattended-runs/) for the service account. Test the required commands in the deployment environment, including access to task control. The CLI's `auto` mode depends on a working terminal sandbox and can still request approval.

Nyanpasu never approves interactive ACP requests. If a denial ends the turn without a reply, it asks the same session once to finish independent work within the original timeout. The blocked operation stays denied. The continuation must confirm completion explicitly or the task fails with a permission error. Both turns are recorded under the same task.

Additional CLI flags such as `--sandbox` can go in `backends.agy.process.command`. For API key authentication, configure [the Gemini provider](https://antigravity.google/docs/settings/?tab=cli) and explicitly forward `GEMINI_API_KEY` through `process.pass_env`.

For GitHub review, install the [required skills](index.md#agent-skills) in the service account's [skill directory](https://antigravity.google/docs/skills/) and configure agent-side GitHub credentials.
