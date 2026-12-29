# Google Antigravity CLI

Required for backends with `driver = "agy"`. [Install Antigravity CLI](https://antigravity.google/docs/install/?tab=cli) as the service user. For a remote machine, run `agy login --no-browser` and complete the sign-in in your browser. Verify the account in the environment that runs Nyanpasu.

```bash
agy --version
agy login --status
agy acp --help
agy models
```

Ordinary tasks use the [Agent Client Protocol server](https://antigravity.google/docs/cli/acp/) over stdio. Nyanpasu opens a session with `session/new` or resumes its exact ID with `session/resume`. Each turn owns a subprocess. The native session survives service restarts. Tasks requiring JSON Schema use [headless mode](https://antigravity.google/docs/cli/headless/) with `--json-schema` and streaming JSON.

For ordinary tasks, Nyanpasu starts a new session with a [custom agent](https://antigravity.google/docs/cli/commands/agents/) in a private temporary `--add-dir` directory. That agent contains the role, task controls and initial memory. The CLI retains the agent on resume, so subsequent launches omit the agent file and both flags. This was tested with CLI 1.6.4. Sessions created with the older temporary rules keep their existing history and receive no retroactive agent definition.

The agent declares its tools explicitly. In CLI 1.6.4 the default custom agent lacks `run_command`, which reviews need for GitHub and task control. Resuming a session keeps its original tools, so start a fresh session to apply changes to this list. Native permission settings still govern tool execution.

One-shot memory jobs use a temporary always-on rule. With CLI 1.6.4, combining `--agent` and `--json-schema` can return success without `structured_output`. Nyanpasu requires the native structured result.

The adapter was tested with CLI 1.5.31 and active input with 1.5.32. While a prompt is running, another `session/prompt` on the same ACP stream releases the earlier RPC with `end_turn`. Nyanpasu waits for the latest reply and groups both native inputs under the same task turn. JSON Schema tasks and permission-denial continuations do not accept updates.

Keep `$HOME/.gemini` persistent. The Dashboard and memory extraction read `brain/<conversation_id>/.system_generated/logs/transcript_full.jsonl` under `$HOME/.gemini/antigravity-cli`.

## Estimated cost

**Runtime → Usage** estimates the USD equivalent of Gemini Carbon, Neon, Helium and Hydrogen calls linked to Nyanpasu tasks using [Gemini Standard API rates](https://aistudio.google.com/docs/pricing). The estimate includes cache reads and thinking tokens. When a context compaction record omits the model, Nyanpasu estimates its cost using the preceding planner response's model in the same session. Calls without a known model or matching rate remain unpriced.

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
