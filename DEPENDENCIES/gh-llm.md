# gh-llm

Required by the current GitHub reviewer instructions for structured PR context, pinned review locations, threads, and review submission.

## Prerequisites and installation

Requires [Python](python.md), [uv](uv.md) for this installation method, and authenticated [gh meeting the reviewer minimum version](github-cli.md#minimum-version). The current upstream Python minimum is documented in [requirements](https://github.com/ShigureLab/gh-llm#requirements).

```bash
uv tool install --python 3.14 gh-llm
gh-llm --version
```

Also install the separate [github-conversation skill](github-conversation.md). Verify repository access with a read of a real PR, following the [upstream quick start](https://github.com/ShigureLab/gh-llm#quick-start).

The [upstream installation guide](https://github.com/ShigureLab/gh-llm#install) also offers a `gh llm` extension. The standalone executable above matches Nyanpasu's default `plugins.settings.github_reviewer.gh_llm_bin = "gh-llm"`.

## Web attachment upload

The native attachment backend needs a build of gh-llm with `attachment upload` and the gh-image extension in the service user's GitHub CLI environment. Install the exact PR revision below until a release includes the command. [Upstream change](https://github.com/ShigureLab/gh-llm/pull/105)

```bash
uv tool install --python 3.14 'gh-llm @ git+https://github.com/ShigureLab/gh-llm.git@333c3b2258df4d0fd6026a69ee17a9170441bd29'
gh extension install drogers0/gh-image --pin v1.4.1
gh-llm attachment upload --help
```

Provision the bot's GitHub web session in a private file readable by the service (mode `0600`). Set `projections.assets.session_file` to its absolute path. The reviewer supplies `GH_SESSION_TOKEN` only to the upload subprocess and uses its configured GitHub integration for `gh`. The two identities must match. Replace the file when the web session expires. This backend requires web attachment access in the target repository. [gh-image session configuration](https://github.com/drogers0/gh-image/tree/v1.4.1#session-token-override)
