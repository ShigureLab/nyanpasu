# nyanpasu-github-reviewer

GitHub pull request review plugin for Nyanpasu.

This package owns GitHub review behavior: webhook payload parsing, polling, PR state baselines, `gh-llm` review prompts, and GitHub-facing review policy. Shared GitHub config/workspace/signature helpers come from `nyanpasu-github`. The Nyanpasu core runtime only receives generic `AgentTask` objects.

Each PR maps to one Nyanpasu context key. Follow-up events reuse its workspace and, while the backend and memory audience are unchanged, its native agent session. The worktree is reset to the current PR head before each review task.

## Config

```toml
[plugins]
enabled = ["github_reviewer"]

[backends.codex]
driver = "codex"

[backends.codex.defaults]
model = "your-review-model"
reasoning = "medium"

[tasks.kinds."github_reviewer.review".execution]
backend = "codex"

[plugins.settings.github_reviewer]
github_login = "your-github-login"
review_language = "Chinese"
poll_enabled = true
poll_interval_seconds = 600
ci_poll_interval_seconds = 120 # Set 0 to disable CI polling.
poll_event_pages = 3
poll_max_events_per_cycle = 0
dry_run = false
post_reviews = true

[[plugins.settings.github_reviewer.instruction_docs]]
name = "SOUL.md"
path = "/path/to/SOUL.md"

[plugins.settings.github_reviewer.repos."owner/repo"]
local_path = "/path/to/repo"
github_remote = "https://github.com/owner/repo.git"
base_branches = ["main"]

[[plugins.settings.github_reviewer.repos."owner/repo".instruction_docs]]
name = "AGENTS.md"
path = "/path/to/repo/AGENTS.md"
required = false
```

`instruction_docs` are resolved when the review is prepared for execution. Plugin-level documents apply to every reviewer task; repo-level documents apply to that repo. They join the session's developer instructions rather than being appended to every user message. Configure these as trusted policy documents; PR content and comments remain external task material.

Route reviews with `tasks.kinds."github_reviewer.review".execution` and configure the named backend under `backends.<name>`; see [runtime configuration](../../README.md#runtime-configuration). Install the reviewer skills for every selected CLI through its [native session home](../../README.md#native-session-homes). Agent credentials belong under `backends.<name>.process.env` or `process.pass_env`. Newly admitted reviews use the current routing; queued or interrupted reviews retain their admitted target. Previous sessions remain available in history.

Reviews use the repository's configured memory audience. The default reads public source summaries plus that repository's shared audience and contributes only to the shared audience. Independent-design and correctness-review children have memory disabled. See [background memory](../../README.md#background-memory) for access controls, extraction, and consolidation.

### Paired review

Configure `tasks.kinds."github_reviewer.correctness-review".execution` to enable paired review. The [example](../../examples/config.toml) pairs a Neon xhigh parent with an Astra medium child. Omit the child kind for solo review.

For a new or changed review range, the parent is instructed to start one independent correctness check and examine the scope of the change before reading its result. Both use the same pinned head and verified starting revision. The parent checks the evidence and publishes the combined review. CI-only events and follow-ups on an already verified head skip the pair. The Nyanpasu session tree shows the child as **Correctness review**.

## GitHub Next Projections

The parent reviewer can add a repository's structural comparisons to the existing review dashboard. A graph appears under **审查重点 → 架构与模块关系**. Public declaration changes appear under **用户接口**, with source links at the head for additions and modifications and at the merge base for removals. The parent can explain a graph in one sentence. Mermaid and manually reviewed interfaces remain available alongside it.

1. Install the Projections CLI on the service `PATH`. Architecture animations also need a sandboxed headless browser and FFmpeg. See the [runtime dependencies, container setup and verification commands](../../DEPENDENCIES/projections.md).
2. For repository-specific projections, copy the maintainer-reviewed [.github/projections bundle](examples/relax/.github/projections) to a dedicated directory such as `/srv/trusted/relax/.github/projections`. Mount it read-only in the service. Install updated bundles from reviewed maintainer revisions. The same snapshot supplies the definition and executable code for both sides. Forks can change the input source files. Their projection definitions and preparation scripts do not enter this bundle.
3. Merge the [per-repository TOML example](examples/relax/reviewer.toml) into the service configuration. Set the actual repository checkout, trusted bundle directory, and image publication settings. Each ID selects a definition in the bundle or a packaged Python graph. Its `paths` are repository-relative shell patterns matched against the full PR inventory, including both sides of a rename. Include all extraction inputs. Enable `trust` for reviewed external `access: "files"` extractors that read source as data. The first version supports file analysis without preparing a PR toolchain.
4. For GitHub.com attachments, use `backend = "github-attachments"` as shown in the example. The reviewer uses its existing GitHub user token and uploads to the first suitable destination: the PR's base repository, a writable fork in its network, or a writable repository owned by the reviewer. The dashboard always stays on the original PR. Public PRs use public destinations. For a private or internal PR, explicitly name a same-visibility `restricted_fallback = "OWNER/REPO"` with the appropriate audience before publishing outside the base repository. The uploader reuses the URL for the same render and destination on retries. If upload fails, the dashboard keeps the architecture summary and the control response includes `attachment_warnings`.
5. Alternatively, set `repository` and `branch` in `projections.assets` to publish commit-pinned files in an approved public asset repository. That branch must exist and allow Contents writes from the reviewer.

The reviewer prepares each relevant comparison from the inventory's `merge_base_sha..head_sha`. The cache under `<state_dir>/projections` includes both revisions, the projection settings, the trusted bundle content, and CLI version. `comparison.json` holds the full evidence. `review-inventory` reports each configured projection as `changed`, `empty`, `unmatched`, or `failed`, with an error for failures. Later events retry failures.

The parent chooses which architecture changes to show from each changed projection's `candidates`. On every `review-dashboard` preview or apply, pass the complete selection in `summaries`, for example `{"session-release": "Session cleanup now closes the router binding while the worker remains active."}`. Use the candidate IDs from the current inventory. Entries with a `diagram` render on demand and reuse the cached image. Other selected entries display only the supplied sentence. Omitting `summaries` or passing `{}` clears the previous selection. Public interface projections still refresh automatically. The action uses the observed board revision and rechecks the current inventory and skip label before writing.

With `dry_run = true` or `post_reviews = false`, the same action returns local board data and a `preview_assets` map. Copy those files alongside the result of `gh-slate render nyanpasu-review --config /path/to/boards.toml --profile review --data board.json` to view the animation. Both external writes are disabled in these modes. Omitting the optional `assets` section allows text-only publication with a local image preview.

### Python architecture

The reviewer ships [two Python graphs](src/nyanpasu_github_reviewer/python_graph.py). Enable either or both in an existing repository's settings. This example covers a package installed from `src/`.

```toml
[plugins.settings.github_reviewer.repos."YOUR-ORG/YOUR-REPO".projections]
python_roots = ["src"]
python_ignore = ["myapp.logging_utils"]
enabled = [
  { id = "python-imports", section = "architecture", paths = ["src/*.py"] },
  { id = "python-calls", section = "architecture", paths = ["src/*.py"] },
]
```

- `python-imports` tracks internal module imports across package boundaries, including relative imports and aliases. Top-level modules are separate nodes.
- `python-calls` tracks direct calls to imported top-level functions and inheritance from imported classes across modules, including within a package. It resolves named and qualified imports against declarations in the same revision. Dynamic dispatch, re-exports, star imports and calls inside comprehensions or lambdas are outside its scope.

Both graphs parse source with the Python standard library. `paths` also limits which files supply nodes on both sides. Here `*` matches across directory separators. Set `python_roots` to the directories on the project's import path (default `["."]`). `python_ignore` matches dotted module names with shell patterns. The graphs skip `if TYPE_CHECKING:` bodies. Each changed relationship carries source evidence in `comparison.json`. Moving a line or adding an isolated declaration produces no candidate.

Each connected group of added and removed relationships gets its own candidate ID. Callers of the same function appear together. Unchanged links within a group provide context. To keep the picture readable, only groups of 3–8 nodes with at most 10 links across both revisions offer an animation. Single pairs and larger groups are available as text.

For these packaged IDs alone, omit `definitions` and `trust`. A same-named definition in the configured external bundle takes precedence and follows the external trust setting. The [Relax configuration](examples/relax/reviewer.toml) combines the packaged graphs with its Session, CLI and environment projections.

### User interfaces

Set `section` to the dashboard group for the declarations your repository exposes. Each interface projection produces text entries and runs without a browser or asset repository.

| Section    | Public declaration                                          |
| ---------- | ----------------------------------------------------------- |
| `cli`      | Option such as `--config`                                   |
| `env`      | Registered environment variable                             |
| `commands` | Command invocation, including the executable and subcommand |
| `config`   | User-settable configuration key, qualified by its section   |
| `api`      | Exported symbol, qualified by its public module or type     |
| `http`     | HTTP method and route                                       |
| `formats`  | Public file or wire-format declaration                      |
| `ui`       | User-accessible screen or navigation entry                  |

Use an existing file-based extractor or install a trusted repository-specific one. The entity's `label` supplies the exact public name, its `data` holds the caller-visible fields to compare, and its `evidence` names a repository-relative source file and optional line. Use distinct public names in each group. Set `entity_kinds` to the extractor's public entity kinds when it also emits implementation details. Without a filter, all entities are included. Changes confined to relationships or filtered kinds produce no interface rows.

- The [Nyanpasu commands configuration](examples/nyanpasu/reviewer.toml) uses the [Typer extractor](examples/nyanpasu/.github/projections/commands/extract.py) to read the installed console-script name and directly decorated, visible top-level command names. It covers command registration and naming. The [PR #20 replay](examples/nyanpasu/replay/dashboard.md) shows the added `nyanpasu subtask` command.
- For a repository with an OpenAPI document, copy the [HTTP configuration](examples/openapi/reviewer.toml) and [definition](examples/openapi/.github/projections/http-routes.json). Set both file paths to the public specification. The built-in `openapi-spec` extractor runs with the default trust setting. Selecting `operation` includes routes and their declared signatures. Shared schema changes can be reviewed separately.
- The [Relax configuration](examples/relax/reviewer.toml) selects its CLI and environment registries. Other groups use the same declaration contract when a repository supplies a matching projection.

### Relax #961 replay

The [rendered dashboard](examples/relax/replay/dashboard.md) and [animated PNG](examples/relax/replay/session-release.png) use the squash commit `08fddfb07ac564f87c3d6a3391955f063bd003b0` and its parent `3ae53d814f0470fb8198df52eca3d36d6ff4632c`. The replay uses the same pinned inventory, projection runner, dashboard merge and gh-slate profile as an open PR.

- `session-release` walks the cleanup method and the reachable methods on the known backend adapter. The graph shows statically recognized calls and HTTP endpoint expressions. It has seven changes in two steps for this PR.
- `relax-cli` compares literal flag registrations, aliases, explicit argparse fields, `reset_arg` defaults and simple named flag wrappers in `relax/utils/arguments.py`. A known existing action keeps its other fields when reset. For inherited actions the source only specifies the reset default and the fallback registration. Dynamic option injection, upstream defaults and runtime expression values are outside this static view.
- `relax-env` reads the name, type, default and Ray propagation setting from `Envs` registrations. It reports changes to the registry. Public support or migration claims need separate evidence. Extraction does not read the values of the registered variables from the host environment.

Run `uv run pytest packages/nyanpasu-github-reviewer/tests/test_projections.py` with the CLI on PATH for the four-push regression. It uses real Git and Projections and substitutes only the browser rendering step and external services. The linked #961 preview used Chromium and FFmpeg.

## Review flow

The plugin binds the GitHub identity, publication permissions, language and live label check to the parent session. [reviewer.md](src/nyanpasu_github_reviewer/instructions/reviewer.md) gives the main reviewer three decisions.

1. **What needs attention?** Read new requests and use the verified range when available. Follow changed behavior into existing callers and recheck open findings. Without verified coverage, review the full diff against the direct base. A previous task head alone cannot establish coverage.
2. **What evidence would settle the question?** Handle a focused change directly. Use the [delegation guide](src/nyanpasu_github_reviewer/instructions/review-workflow.md) for independent work and disputed or high-risk claims. Reuse applicable evidence across turns. Consult the [test guide](src/nyanpasu_github_reviewer/instructions/test-review.md) when detection is in doubt.
3. **Should the author act on it?** Before sending each finding, including saved drafts and rule suggestions, trace a real use on the current head through existing checks. A supported public contract can establish use even without a local caller. Omit hypothetical defenses. Maintenance advice needs a present cost and a specific change that preserves behavior.

The [publication guide](src/nyanpasu_github_reviewer/instructions/review-output.md) covers notifications, threads, severity and submission. The [dashboard guide](src/nyanpasu_github_reviewer/instructions/review-dashboard.md) covers progress and what readers should inspect. A [CI follow-up](src/nyanpasu_github_reviewer/instructions/ci-followup.md) uses the same label and publication boundaries and handles only CI. Mixed events retain the full code review scope.

A fresh review receives the PR, target head, branches and worktree. A verified continuation can receive just the diff range and open findings, or only the triggering notices on the same head. Human requests keep their full text and links. When publication is enabled the plugin supplies the disclosure footer in the developer instructions from the current task's resolved model and reasoning settings.

PR discussion polling combines the issue timeline with the PR review comments endpoint, which supplies inline comments and replies missing from the issue timeline. Both sources share the existing cursor and event journal; webhook and poll deliveries of the same comment version are deduplicated.

When publication is enabled, the agent resumes unfinished review and publication work before applying the silence rule. It may edit or replace its own unpublished review drafts after preserving their content and revalidating findings against the target head. Published discussions remain canonical. A review is complete only after its required publication is verified on GitHub; a completed task or updated dashboard alone does not prove publication succeeded.

The plugin prepares the task after the core acquires its context lease. It refreshes the PR from GitHub, checks that it remains eligible, and uses the same head for the workspace and turn input. Merged events preserve their request context without embedding other prompts. Matching notices can steer an active Codex or Antigravity ACP review. At turn start, a compatible batch queued during preparation or a child wait can join it. A changed head, base or stack requires a separate review. Dedicated CI turns cannot receive review requests.

The `nyanpasu: skip-review` PR label pauses review work, including explicit review requests and CI follow-ups. The service reads live labels before queuing a task and checks them again before starting queued work. In-flight reviewers check live labels before publishing and after child results. Removing the label allows the next review request to proceed.

The parent starts selected children from the pinned changed paths and works on other questions meanwhile. It reuses matching evidence and delivers supported conclusions while coverage continues. Before waiting, it saves open questions and evidence in the plan and updates the dashboard when progress changes. `await` uses `mode: any` for independently useful results or `mode: all` for a combined decision, then the parent ends its turn. The service resumes it with ready results; other children remain active after `any`. The parent reconciles evidence, continues work and awaits remaining necessary children. A failed essential check preserves delivered results and leaves a visible gap. The parent alone publishes.

Across review runs on an open PR, `create` resumes the last completed conversation for `correctness-review`, `ci-analysis`, `codenip` and each `codenip-rule` ID. Each run gets a clean checkout, a new assignment and its own results. Codenip selects rules again. Only the current caller controls the new task. The service archives idle conversations and removes worktrees at completion. A failed or cancelled run, a change in backend or memory access, or closing the PR context starts a fresh history next time. Other roles start fresh. Within one assignment, use `followup` to continue at the original revision.

Child roles are supplied by the plugin. Omit `developer_instructions` in reviewer `create` requests; a nonempty value is rejected before preparation, with instructions to move task-specific constraints into the appropriate task input and retry. Existing persisted children retain their prepared instructions. Custom `purpose` values continue to select the ordinary investigator role.

| Child purpose                                                     | Parent-supplied task input                                                                                                  | Visible child input                                                                                                             |
| ----------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------- |
| Investigator, including custom purposes                           | A self-contained `prompt`; `inputs.review_files`                                                                            | The prompt plus the pinned comparison range, owned paths and path encoding                                                      |
| `redundancy-review`, `convention-review`, `startup-mode-contract` | A focused maintenance question in `prompt`; `inputs.review_files`; omit `kind`                                              | The investigator role, shared maintenance criteria and pinned assignment                                                        |
| `test-audit`                                                      | A concrete test-quality question in `prompt`; `inputs.review_files`                                                         | The prompt and pinned assignment, under the fixed test-review role                                                              |
| `correctness-review`                                              | Requirements and sources in `prompt` only                                                                                   | All pinned PR files and the current review range in an independent worktree                                                     |
| `codenip`                                                         | Reviewed range and relevant requirements in `prompt`, `inputs.review_files` and optional `inputs.pr_body`                   | Installed Codenip index and pinned assignment on the Sol coordinator route                                                      |
| `codenip-rule`                                                    | A focused question in `prompt`; coordinator supplies `inputs.rule` and `inputs.review_files`                                | A single installed rule and pinned assignment on the Luna worker route                                                          |
| `independent-design`                                              | `inputs.review_files` for assignment; `reason`, sourced `requirements`, and optional `constraints`, `non_goals`, `unknowns` | Base snapshot and structured design inputs only; the required caller `prompt`, author paths and head metadata are not forwarded |
| `ci-analysis`                                                     | A focused `prompt`; `inputs.fingerprint` from `ci-refresh`                                                                  | The prompt and the service-refreshed, frozen CI snapshot                                                                        |

Other investigator/test-audit `inputs` are rejected rather than silently stored; put contract sources, evidence and constraints in the prompt. The service keeps scope and reference manifests as task metadata and renders only the fields each role should see. Role instructions do not inherit the parent review's conversation or configured instruction documents; include the applicable contracts as task input without transferring implementation hints to an independent designer.

Review prioritizes redundancy and applicable repository rules or meaningful conventions, using the shared [maintenance criteria](src/nyanpasu_github_reviewer/instructions/design-comparison.md). Maintenance findings need a concrete improvement and preserved behavior, without requiring a bug. Broader changes can use parallel redundancy and convention investigators over shared files; the parent owns global boundaries and reconciles proposals. Their default kinds are `github_reviewer.redundancy-review` and `github_reviewer.convention-review`; the [example configuration](../../examples/config.toml) routes both and `test-audit` to Codex `gpt-6-luna/high`, independently of the parent and independent designer. Correctness investigation follows material changed contracts or simplification risks. No scored checklist, finding quota or retention table is required. Independent design remains selective; completion and approval require supported coverage, not simplification records.

CI owns broad regression testing. Reviews may run only a small handful of individually selected cases to settle concrete uncertainties; whole files/directories, suite runs and mutation campaigns are excluded. Parent and children reuse matching evidence rather than repeating each other's tests.

One review tree consumes one `runtime.concurrency` slot, including while the root waits. With this limit set to 1, other root reviews wait for the entire tree, including asynchronous deep review, to finish. Each active reviewer, coordinator and rule worker also uses one shared `runtime.turn_concurrency` slot. A parent releases its turn slot while waiting for children. New events for the same PR remain serialized to protect its workspace. A resumed parent rechecks the head before using old evidence or publishing.

### Improvement suggestions

[Codenip](../../DEPENDENCIES/codenip.md) is enabled by the installed `codenip_skill` path and explicit model routes. For a new or changed diff, Sol selects up to eight relevant rules from the installed catalog and calls `codenip-dispatch` to freeze and queue them. It can select none. One Luna child per selected rule decides applicability. Before publishing, the reviewer checks the proposed change against a real use and keeps the rule marker, such as `[TST002]`.

The dashboard shows confirmed simplification proposals and their counts under **改进建议（非阻塞）**. Pending or incomplete work gets a brief status. Retain-only results stay in the data.

### CI follow-ups

Code review starts on PR activity and does not wait for CI to finish. While polling is enabled, a separate lightweight loop observes every eligible open PR's current checks every `ci_poll_interval_seconds` (default 120 seconds; 0 disables this loop). It does not depend on a new commit, comment, or PR `updated_at` change. A newly completed failure or a change that removes/replaces a recorded failure queues a CI-only follow-up in the same PR context. Queued, running, successful, and unchanged checks do not create follow-ups. Checks on the current head and its current merge-test commit are associated with the PR, including fork PRs; Actions run attempts distinguish reruns at the same head. Failed GitHub reads preserve the previous observation.

The parent calls task-control `ci-refresh` at review start, before final publication, and before publishing CI evidence. Failures are delegated with `purpose: ci-analysis` and `inputs: {"fingerprint": "<observed fingerprint>"}`. The service pins the actual failure instances and supplies the child prompt; CI analysis does not require the changed-file inventory or `review_files`. The child reads bounded logs and necessary context, returns evidence privately, and does not fix, rerun, or publish CI. The parent alone updates the optional CI section in the existing review dashboard. A child failure leaves an explicit analysis gap; it does not downgrade completed code review stages.

Configure a fast model for this child independently from the reviewer. For the previously configured Claude-compatible provider alias:

```toml
[tasks.kinds."github_reviewer.ci-analysis".execution]
backend = "claude"
model = "deepseek-v4.1-flash-ali"
reasoning = "xhigh"
```

This requires a `claude` backend with provider credentials that serve the alias. For CI-only follow-ups, the service uses `gh-slate` on its own PATH and the configured GitHub integration to clear recovered failures or reuse existing dashboard evidence. It checks live PR eligibility, the CI snapshot, and the dashboard revision before publishing. New failure instances enter the regular `github_reviewer.review` session for analysis. When ordinary review events and CI events coalesce, the parent performs the ordinary review and handles CI alongside it. Same-PR serialization and root concurrency limits still apply. A long active review may delay its queued CI follow-up.

## Run

When installed as a Nyanpasu plugin, `nyanpasu serve` starts the plugin and its poller if `poll_enabled = true`.

```bash
export NYANPASU_HOME="$HOME/.nyanpasu"
uv run nyanpasu serve
```

Nyanpasu always reads `$NYANPASU_HOME/config.toml`, defaulting to `~/.nyanpasu/config.toml`.

Webhook endpoint:

```text
POST /plugins/github-reviewer/webhook
```

A GitHub request for an individual reviewer adds that perspective to a matching active review. A reviewer already included in its prompt needs no additional notice. Without a matching active review, the request queues a follow-up even on an unchanged head. The webhook and the timeline poller both recognize requests. Nyanpasu checks the live reviewer list at admission and again before starting work. It drops withdrawn requests while preserving other queued triggers. Team requests do not select individuals. A request addressed to the configured agent retains the normal direct request behavior.

During a code review, the main agent and Codenip coordinator can receive relevant historical checks within their own memory budgets, capped at 750 and 360 UTF-8 bytes respectively. The usual limit is three checks. For larger request lists, additional reviewers can supply one each within the same byte cap. When full checks would crowd out another requested reviewer, the service uses the short subject and keeps the applicability condition when space allows. A check needs a matching whole topic or the exact path of a cited comment before ranking. When reviewers are pending, only their matching checks qualify. A newly requested reviewer gets priority and each matching reviewer gets a first choice before another gets a second. Without requests, checks require evidence from at least two distinct PRs. If no history matches, the review proceeds normally. Nyanpasu makes its own assessment and cannot approve or comment on another reviewer’s behalf.

To explicitly request a review, include `/review` in a PR comment, inline review comment, or review body, just like mentioning the configured `@github_login`. The command is case-insensitive and must be a standalone token (for example, `please /review`); strings such as `/reviewer`, `docs/review`, and `https://example.com/review` do not match. Mentions and commands on Markdown blockquote lines do not trigger a review. A direct request outside a quote retains the full comment for context. New and edited comments are supported through both webhooks and polling. Comments and reviews authored by the configured agent itself are ignored.

Manual plugin commands:

```bash
uv run nyanpasu-github-reviewer poll --once
uv run nyanpasu-github-reviewer poll
uv run nyanpasu-github-reviewer review owner/repo 123
```

The poller combines repository events, PR state polling, and PR timeline polling into one event journal. The first run records the current cursors and snapshots without processing older work; later runs compare PR state and process timeline events after those cursors. Already journaled events and already admitted logical events are skipped across webhooks and polling. `poll_max_events_per_cycle = 0` dispatches every matching journal event in the poll window; a positive value is an explicit per-cycle cap.

### Stacked pull requests

GitHub stack metadata comes from the PR REST API; the service does not require a local `gh stack` installation or checkout. For a stack member, `base_branches` applies to the stack's trunk. For an ordinary PR it applies to the direct base. In both cases, the review diff uses the PR's direct base and its merge-base with the head. Session, worktree, coalescing and cleanup ownership remain per PR.

Discovery lists recent PRs without a direct-base filter and also scans every open PR page. The open scan is not limited by `poll_event_pages`, so old upper layers remain visible. Previously open snapshots missing from discovery are fetched individually, so closures still trigger cleanup after falling outside the recent page window, regardless of direct base or stack membership. State comparison includes stack membership and direct-base SHA changes for upper layers, even when the head and PR `updated_at` are unchanged. Moving the trunk alone does not schedule the whole repository for review. Timeline reads remain incremental and respect the target-branch policy.

Each task pins a review inventory, including the direct base ref and merge-base. Its `inventory_id` stays unchanged when the target advances without changing the effective diff. The Dashboard source and scope use that inventory ID so a retarget or changed merge-base cannot reuse a head-only scope record. The root reviewer calls the task-control action `review-verify` immediately before publication to recheck current eligibility and the comparison range. A mismatch requires a new review run; a recovered inventory from before range tracking also requires a new run. This verifies the observed GitHub state, not an atomic lock across a later GitHub write.

Before queuing an automatic code follow-up, the service can skip a base refresh for both stacked and ordinary PRs. It compares against a completed review on the same base branch. A base advance qualifies when the PR diff is identical or Git reproduces the exact result of a clean rebase or upstream merge. The service verifies each merge when a poll spans several refreshes. Conflicts, extra changes, explicit requests and unfinished review still get normal coverage. CI follow-ups still track the current head.

Existing dashboards retain their embedded definitions until the next warranted update selects the bundled profile. On that update, use the source supplied by the service and reconcile scope against the new inventory. A metadata-only update with unchanged scope and verified completed publication follows the normal silence rule. Stack review findings belong to the layer introducing them; approving a layer does not establish that the whole stack is ready to merge.

## Review Dashboard

The reviewer maintains one dashboard named `nyanpasu-review` on each PR. Install [**gh-slate 0.1.3 or newer**](../../DEPENDENCIES/gh-slate.md) for both the service and the selected agent. Update the [gh-slate skill](../../DEPENDENCIES/gh-slate-skill.md) separately.

```toml
[backends.codex]
driver = "codex"

[backends.codex.process.env]
GH_TOKEN = { cmd = ["gh", "auth", "token", "--hostname", "github.com", "--user", "your-bot-login"] }

[plugins.settings.github_reviewer]
github_login = "your-bot-login"
```

For code review, use `review-dashboard` for both preview and publication, including repositories without projections. The service uses the bundled [profile](src/nyanpasu_github_reviewer/templates/boards.toml), [template](src/nyanpasu_github_reviewer/templates/review.md.j2) and [schema](src/nyanpasu_github_reviewer/templates/review.schema.json). Create with complete [data](src/nyanpasu_github_reviewer/templates/review.example.json). For updates, pass the observed revision, pinned inventory ID and only the changed fields.

```json
{
   "revision": 6,
   "inventory_id": "<inventory_id from review-inventory>",
   "changes": {
      "findings": { "F5": { "status": "resolved" } },
      "simplification": null
   },
   "preview": true
}
```

This preserves F5’s discussion and removes the outdated recommendation. Omitted fields remain unchanged except for the pinned source and automatically refreshed projections. Supply new findings in full, existing findings by changed field, and `review_focus` by changed section. Other fields replace their whole value. Use `null` to remove optional fields. For `similar_prs`, `null` means the search was unavailable.

The service reads the verified slate and sends RFC 6902 operations to gh-slate with `--patch` and `--if-revision`. Inspect the preview diff and size budgets, submit without `preview` and verify with `state verify --json`. A conflict requires a fresh read. Dedicated CI follow-ups update only CI and preserve the reviewed source and embedded definition. Restart the service after upgrading the reviewer package.

The template uses gh-slate's `dictsort_natural` filter to display finding IDs in numeric order (`F1`, `F2`, …, `F10`) without changing IDs or canonical thread links, and `md_body` to render dynamic bare HTTP(S) links in summaries, explanations, and evidence. Body links preserve their display text, query, and fragment. Surrounding prose stays escaped, and text in matching backticks stays literal. Finding and rule links use `md_link`, and file paths use `md_code`.

Each `review_focus.architecture` or `review_focus.other` point can be plain text or an object with ordered `parts`. For named links, interleave text and `{"label": "…", "url": "…"}` objects as in the bundled example. The template joins parts without adding spaces and renders links with `md_link`. Convert inline Markdown links to parts when updating a dashboard.

The dashboard has Chinese headings and shows the analyzed head SHA, review status, change summary, **审查重点** with changed public entry points grouped by kind, one named CLI option, environment variable or other public interface per bullet with its caller impact and source, the main changes in how modules interact (with a projection or Mermaid diagram when useful), similar PRs with one sentence per verified relationship, and other PR-specific concerns, general/deep stages, and findings with priority, resolution status, canonical thread links, and optional rule-source links. Pending findings appear in an expanded table; resolved and superseded findings remain in a collapsed table. The five columns show the stable finding ID, severity badge, linked title with optional metadata, resolution status, and rule source. Severity cells contain the badge without a repeated priority label. Badge dimensions are fixed, and ID/status cells do not wrap. The head SHA is plain text so GitHub can link the commit automatically. Dashboard and review comments use the same 62×18 `<picture>` markup from the template, with SVG sources for dark and light themes. Summaries and finding titles follow `review_language`. The statuses are `not_reviewed`, `reviewing`, `preliminary`, `approved`, `changes_requested`, `comment`, and `incomplete`. `preliminary` delivers completed general results while deep work remains pending or running; an unfinished review never displays approval. Each stage records its own scope and outcome. The disclosure text comes from the current turn's model declaration; the Nyanpasu name links to the project repository in both review/comment and dashboard footers. Detailed findings remain in their threads.

The optional **CI 异常** table appears only while current failures exist. It shows their check version, job links, cause or uncertainty, evidence, and next steps. CI has its own source SHA and execution identities; adding, updating, or removing the section leaves existing review conclusions and coverage intact. No failures means no CI section, including after recovery or replacement by a new commit. If CI fails before a review dashboard exists, a `not_reviewed` dashboard records only the observed head/base and pending stages; it cannot claim coverage, findings, or approval. A later code review supplies the full pinned inventory. Recovery removes the CI section without deleting the review dashboard.

General/deep progress and optional simplification proposals use tables. **改进建议** shows confirmed simplifications. Simplification includes only investigated production/test scopes: `recommended` contains supported remove/merge/replace proposals, while `completed` contains retain-only decisions and is hidden. Rule sources remain a dedicated finding column with a verified title/URL or “—”. Deep completion accepts dashboards without simplification records. Nonblocking simplification findings retain `kind: simplification` and canonical discussion links. These checks enforce structure, not evidence quality. On the next warranted definition update, revalidate older completed records into recommended or retain-only outcomes; preserve rejected/historical evidence in the existing plan and published finding identity. Do not reopen past reviews merely to migrate the display.

**TODO:** After all persisted dashboard findings using legacy P0 have been migrated to P1, remove P0 from the schema and template mapping.

Preview the bundled example from the repository root without writing to GitHub:

```bash
gh-slate render nyanpasu-review \
  --config packages/nyanpasu-github-reviewer/src/nyanpasu_github_reviewer/templates/boards.toml \
  --profile review \
  --data packages/nyanpasu-github-reviewer/src/nyanpasu_github_reviewer/templates/review.example.json
```

When a review warrants a visible update, the agent updates the dashboard while reviewing and again with the outcome before finishing. After earlier review and publication are verified complete, automatic follow-ups with no new code, evidence, finding status, decision, or explicit request leave it unchanged. `dry_run = true` or `post_reviews = false` prohibits all GitHub writes, including draft management and dashboard updates. Comments authored by the bot are ignored by event handling, preventing self-triggered review tasks.

Publication receipts and failures are available through the agent's tool output and final message in the session transcript. If the agent is interrupted before updating the dashboard, inspect its task record; the service does not publish on its behalf.

## Webhook-Like Polling Design

Webhook delivery is the reference behavior for this plugin. A GitHub webhook gives every event a concrete event type, action, payload, and delivery id. Polling must approximate that event stream before handing work to Nyanpasu; it should not directly dispatch raw poll results.

GitHub repository events are useful as a fast activity feed, but they are not a complete webhook replacement. They can be delayed and may miss fork pull-request head updates that are visible in the pull request timeline. For example, a fork PR can receive a new commit without a usable `PullRequestEvent` / `synchronize` item in the upstream repository events feed. The polling design therefore uses multiple sources and normalizes them into one internal event journal.

### Canonical Event

Every webhook or poll result is first converted into a canonical event:

```text
CanonicalGitHubEvent
- delivery_id
- source
- repo
- pr_number
- github_event
- action
- event_created_at
- dedupe_key
- payload_json
```

For real webhooks, `delivery_id` is GitHub's delivery id. For synthetic polling events, `delivery_id` is generated by Nyanpasu. Both the poll journal and core task admission use the same `dedupe_key` rules. Examples:

```text
pull_request:synchronize:<repo>#<pr>:<new_head>
pull_request:opened:<repo>#<pr>:<head>
issue_comment:<comment_id>:<version_digest>
pull_request_review_comment:<comment_id>:<version_digest>
pull_request_review:<review_id>:<version_digest>
```

Comment and review versions include the body and available update/submission time, so new comments and later edits remain separate requests. Timeline delivery ids also include the item update time. Events without a shared occurrence identity, including repeated reviewer requests and CLI manual reviews, retain their delivery identity rather than collapsing all requests on the same PR head.

The poller writes canonical events to a journal before dispatch. Webhooks submit directly; both paths construct `AgentTask` objects with the shared event dedupe key.

### Polling Sources

`repo_events_poll` reads GitHub repository events. It is a low-latency source for comments, reviews, closes, and some pull request state changes. It is not the source of truth for PR head changes.

`pr_state_poll` reads pull request metadata sorted by `updated` time and compares it with stored PR snapshots. Snapshot diffs generate webhook-like pull request events:

```text
new open PR after cold start baseline -> pull_request.opened
closed from open                     -> pull_request.closed
reopened from closed                 -> pull_request.reopened
draft true -> false                  -> pull_request.ready_for_review
head_sha changed                     -> pull_request.synchronize
title/body changed                   -> pull_request.edited
base_ref changed                     -> pull_request.edited or policy skip
stack membership/trunk changed       -> pull_request.edited or policy skip
upper-layer base_sha changed         -> pull_request.edited, even without updated_at changes
```

This source is required to detect fork PR commits reliably. A changed `head_sha` should synthesize `pull_request.synchronize` even when repository events did not expose one.

`pr_timeline_poll` reads the timeline for PRs that changed recently. It generates canonical events for user-visible conversation:

```text
IssueComment                  -> issue_comment.created/edited
PullRequestReviewComment      -> pull_request_review_comment.created/edited
PullRequestReview             -> pull_request_review.submitted/edited
ReviewDismissedEvent          -> pull_request_review.dismissed
Commit                        -> auxiliary evidence for synchronize
```

Timeline commit items can help explain why a follow-up happened, but `pr_state_poll` remains the authoritative source for current head state.

### Cursors And State

Polling state should be explicit and restartable:

```text
github_repo_event_cursors(repo, last_event_created_at, cursor_event_ids)
github_pr_updated_cursors(repo, last_updated_at, pr_node_ids_at_same_ts)
github_pr_snapshots(repo, pr_number, node_id, state, draft, base_ref, base_sha, stack_json, head_ref, head_repo, head_sha, title_hash, body_hash, updated_at)
github_pr_timeline_cursors(repo, pr_number, last_item_created_at, node_ids_at_same_ts)
github_event_journal(dedupe_key unique, delivery_id, status, payload_json)
```

Timestamp cursors must also keep the ids seen at that timestamp. This avoids losing multiple GitHub events or PR updates that share the same second.

### Startup Semantics

On cold start, review polling establishes cursors and PR snapshots without dispatching historical review work. New review events are only produced after the baseline. CI observation inspects current state immediately: existing current failures can create a CI-only follow-up, while an all-green baseline is silent. It does not replay historical failed runs.

On restart, polling resumes from the persisted cursors and snapshots. If multiple events for the same PR arrive between two polls, all canonical events are written to the journal in chronological order. The dispatcher may coalesce events for the same context into one agent turn, but the journal should still retain the individual event records for auditability.

### Dispatch And Coalescing

The dispatcher processes journal events with status transitions:

```text
pending -> running -> completed
pending -> running -> failed
pending -> skipped
```

`dedupe_key` prevents replaying the same logical event. The Nyanpasu core still owns per-context serialization, so events for the same PR cannot run concurrently in the same worktree.

Reviewer tasks opt into core coalescing. An incoming synchronize event can join a compatible review for the same PR for as long as that review is still queued. Other incoming events use the configured coalescing window. The plugin prepares the merged task using all its triggers and the current GitHub PR state. A PR creation event and a synchronize event can therefore become one initial turn at the current head. Coalescing never embeds complete task prompts and does not force an initial task into follow-up mode merely because another task is queued.

Automatic follow-up events should not post noise. If an existing unresolved thread already covers the issue and the new event adds no new evidence or decision, the review turn may be skipped or summarized internally. Explicit user mentions and review-thread replies still deserve a GitHub-visible response when relevant.

### Known Limits

Polling cannot perfectly reproduce every GitHub delivery. If a comment is created and deleted between poll cycles, the plugin may never see it. If many commits land between cycles, the review should compare the last reviewed head against the latest head rather than replaying every intermediate commit as separate agent turns.

The reliability goal is not byte-for-byte webhook replay. The goal is to avoid missing actionable final state changes, especially fork PR head updates, mentions, review-thread replies, and review decisions.
