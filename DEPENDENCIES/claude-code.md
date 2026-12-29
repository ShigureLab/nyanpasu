# Claude Code

Required when a task selects a configured backend whose driver is `claude-code`.

## Prerequisites and installation

Use the [official setup guide](https://code.claude.com/docs/en/setup) for supported platforms, installers, and authentication. You need network access and a supported account or API provider with access to the configured model. The native installation does not require Node.js; the npm installation has its own Node.js requirements.

Verify the executable, then sign in and complete a small read-only task as the service account:

```bash
claude --version
claude
```

Nyanpasu requires a CLI compatible with its stream output, session resume, and configured permission mode. The default is `permission_mode = "auto"`, which also needs account/model support. See the [configuration example](../examples/config.toml) for default CLI arguments and [backend configuration](../docs/configuration.md#backends) for fallback settings.

New sessions receive `--append-system-prompt` once. Keep [system prompt snapshots](https://code.claude.com/docs/en/cli-reference#system-prompt-flags-in-resumed-conversations) enabled so `--resume` reuses that prompt. Remove `--system-prompt-snapshot off` from older custom launch commands. Use a version that records prompts in your environment (tested with 2.1.295). Claude controls snapshot lifetime across compaction.

Claude Code [discovers project instructions](https://code.claude.com/docs/en/memory#agentsmd) according to its version and settings. Direct `AGENTS.md` support requires v2.1.277 or later. By default, a project `CLAUDE.md` or `CLAUDE.local.md` in the working directory or an ancestor takes precedence. On older versions, use `CLAUDE.md` with an `@AGENTS.md` import.

Install the [reviewer skills](index.md#agent-skills) for Claude and configure credentials through `backends.claude.process.env` or `backends.claude.process.pass_env`. Set `backends.claude.process.command` for a custom executable. Preserve its configuration and native session history across restarts.

Configure the required skills through [native session homes](../docs/configuration.md#native-session-homes) and the native CLI’s discovery settings. Verify discovery as the service account with the backend’s configured environment.
