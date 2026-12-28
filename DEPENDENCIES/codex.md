# Codex CLI

Required when a task selects a configured backend whose driver is `codex`.

## Prerequisites and installation

Follow the [official Codex CLI installation guide](https://learn.chatgpt.com/docs/codex/cli) for your OS, then complete [authentication](https://learn.chatgpt.com/docs/auth) as the account that will run Nyanpasu. You need network access and an account/provider that can use the configured model. A standalone installation does not require Node.js; an npm installation needs Node.js/npm.

On Linux and WSL2, also install [bubblewrap](bubblewrap.md) and verify sandboxed command execution. A successful model response or `codex --version` alone does not establish that shell tools can run.

Verify the executable and complete a small read-only task before enabling the service:

```bash
codex --version
codex
```

Nyanpasu uses Codex's app-server interface. Select a CLI supporting the runtime settings in [config.py](../src/nyanpasu/config.py) and the interface used by [codex.py](../src/nyanpasu/codex.py), including automatic permission review, `thread/memoryMode/set`, and `thread/inject_items`. Configure `backends.codex.process.command` when the executable is not on the service's `PATH`.

Nyanpasu uses `thread/inject_items` once on a new thread for the role, task controls and recalled memory. An ordinary resume relies on native history. If compaction removes the original developer message, Nyanpasu restores the missing text from the native journal without querying memory again. Codex discovers [workspace rules](https://learn.chatgpt.com/docs/agent-configuration/agents-md) independently. Updating `thread/resume.developerInstructions` alone does not add new instructions to the resumed model input in CLI 0.159.0 or 0.163.0; `turn/start.additionalContext` truncates long instruction blocks. The offline regression test exercises full-length instructions and existing sessions against the actual app-server with a local Responses fixture; it needs no API credentials or model access:

```bash
NYANPASU_TEST_CODEX=/path/to/codex uv run pytest tests/test_codex_instructions.py -q
```

Install the [reviewer skills](index.md#agent-skills) for this backend and configure credentials through `backends.codex.process.env` or `backends.codex.process.pass_env`. See [runtime configuration](../README.md#runtime-configuration); retain the backend's native history so the Dashboard can read earlier sessions.

Configure the required skills through [native session homes](../README.md#native-session-homes) and the native CLI’s discovery settings. Verify discovery as the service account with the backend’s configured environment.
