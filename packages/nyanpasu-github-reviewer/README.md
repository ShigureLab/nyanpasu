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

[plugins.settings.github_reviewer.repos."owner/repo"]
local_path = "/path/to/repo"
github_remote = "https://github.com/owner/repo.git"
base_branches = ["main"]
```

The reviewer includes its role and publication rules by default. The selected CLI discovers project conventions in the review workspace. Keep trusted reviewer policy separate from files that a PR can change.

Set [task routing](../../docs/configuration.md#task-routing) with `tasks.kinds."github_reviewer.review".execution` and configure the named backend under `backends.<name>`. Install the reviewer skills for every selected CLI through its [native session home](../../docs/configuration.md#native-session-homes). Agent credentials belong under `backends.<name>.process.env` or `process.pass_env`. New reviews use the current routing. Queued or interrupted reviews retain their original target. Previous sessions remain available in history.

The default [repository memory](../../docs/memory.md#access) requires a [server token](../../docs/configuration.md#authentication). Reviews read public source summaries and the repository's shared memory, and contribute only to the latter. Independent-design and maintainability-review children have memory disabled.

### Paired review

Configure `tasks.kinds."github_reviewer.maintainability-review".execution` to enable paired review. The [example](../../examples/config.toml) pairs an Astra xhigh parent with a Neon xhigh child. Omit the child kind for solo review.

For a new or changed review range, the parent checks correctness while one [independent reviewer](src/nyanpasu_github_reviewer/instructions/maintainability-review.md) looks only at long-term maintenance costs. Suggestions should simplify changes to existing rules and preserve differences that callers rely on. Both reviewers use the same pinned head and verified starting revision. The parent verifies the evidence and publishes the combined review. CI-only events and follow-ups on an already verified head skip the pair. The session tree shows the child as **Maintainability review**.

## Review flow

The [main reviewer](src/nyanpasu_github_reviewer/instructions/reviewer.md) checks correctness first, following real callers and comparing entry points with the same contract. Design advice should address a current cost and preserve behavior. The [delegation guide](src/nyanpasu_github_reviewer/instructions/review-workflow.md) covers paired review, specialist questions and resuming work.

Use `review-message` with `body` to prepare a review or reply. For an inline issue add `finding`, for example `{"body":"The result is discarded.","finding":{"priority":"P2","title":"Missing result"}}`. The tool returns the formatted Markdown in `body` with the current disclosure and optional badge. It cannot publish. Pass only `body` to gh-llm by file or stdin after verification.

The [publication guide](src/nyanpasu_github_reviewer/instructions/review-output.md) covers notifications, threads, severity and submission. The [dashboard guide](src/nyanpasu_github_reviewer/instructions/review-dashboard.md) covers progress and what readers should inspect. A [CI follow-up](src/nyanpasu_github_reviewer/instructions/ci-followup.md) uses the same label and publication boundaries and handles only CI. Mixed events retain the full code review scope.

A fresh session receives the PR, target head, branches and worktree. Follow-ups report only what changed, including new reviewer requests and the full text and links of human comments. Code updates include the diff from the last verified review. Without a verified baseline or when a new reviewer calls for a fresh look, the notice identifies the full range.

On follow-up, `review-inventory` supplies open findings and the subtasks required for the current range. After a wait, the same session receives the new results without repeating the original request.

PR discussion polling combines the issue timeline with the PR review comments endpoint, which supplies inline comments and replies missing from the issue timeline. Both sources share the existing cursor and event journal; webhook and poll deliveries of the same comment version are deduplicated.

When publication is enabled, a direct review request, `/review` or manual run requires a submitted GitHub review even if the head and verdict are unchanged. One verified submission with a conclusion in its body on the current head can cover several earlier requests. A draft, dashboard update or empty `COMMENTED` record from a thread reply leaves delivery pending. The reviewer may replace its own drafts after saving their content and revalidating findings on that head.

Automatic follow-ups can stay quiet when the assessment is unchanged and no request remains open. A verified fix or withdrawn recommendation deserves a public explanation even when the verdict stays the same. Questions and requests for confirmation get a reply in the original thread.

The plugin prepares the task after the core acquires its context lease. It refreshes the PR from GitHub, checks that it remains eligible, and uses the same head for the workspace and turn input. Merged events preserve their request context without embedding other prompts. Matching notices can steer an active Codex or Antigravity ACP review. At turn start, a compatible batch queued during preparation or a child wait can join it. A changed head, base or stack requires a separate review. Dedicated CI turns cannot receive review requests.

The `nyanpasu: skip-review` PR label pauses review work, including explicit review requests and CI follow-ups. The service checks live labels at admission, at task start, on `review-verify` and before dashboard writes. Reviewers check labels after child results and before direct GitHub writes. Removing the label allows the next review request to proceed.

The parent starts selected children from the pinned changed paths and works on other questions meanwhile. It reuses matching evidence and delivers supported conclusions while coverage continues. Before waiting, it saves open questions and evidence in the plan and updates the dashboard when progress changes. `await` uses `mode: any` for independently useful results or `mode: all` for a combined decision, then the parent ends its turn. The service resumes it with ready results; other children remain active after `any`. The parent reconciles evidence, continues work and awaits remaining necessary children. A failed essential check preserves delivered results and leaves a visible gap. The parent alone publishes.

Across review runs on an open PR, `create` resumes the last completed conversation for `maintainability-review`, `ci-analysis`, `codenip` and each `codenip-rule` ID. Each run gets a clean checkout, a new assignment and its own results. Codenip selects rules again. Only the current caller controls the new task. The service archives idle conversations and removes worktrees at completion. A failed or cancelled run, a change in backend or memory access, or closing the PR context starts a fresh history next time. Other roles start fresh. Within one assignment, use `followup` to continue at the original revision.

Child roles are supplied by the plugin. Omit `developer_instructions` in reviewer `create` requests; a nonempty value is rejected before preparation, with instructions to move task-specific constraints into the appropriate task input and retry. Existing persisted children retain their prepared instructions. Custom `purpose` values continue to select the ordinary investigator role.

| Child purpose                                                     | Parent-supplied task input                                                                                                  | Visible child input                                                                                                             |
| ----------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------- |
| Investigator, including custom purposes                           | A self-contained `prompt`; `inputs.review_files`                                                                            | The prompt plus the pinned comparison range, owned paths and path encoding                                                      |
| `redundancy-review`, `convention-review`, `startup-mode-contract` | A focused maintenance question in `prompt`; `inputs.review_files`; omit `kind`                                              | The investigator role, shared maintenance criteria and pinned assignment                                                        |
| `test-audit`                                                      | A concrete test-quality question in `prompt`; `inputs.review_files`                                                         | The prompt and pinned assignment, under the fixed test-review role                                                              |
| `maintainability-review`                                          | Requirements and sources in `prompt` only                                                                                   | All pinned PR files and the current review range in an independent worktree                                                     |
| `codenip`                                                         | Reviewed range and relevant requirements in `prompt`, `inputs.review_files` and optional `inputs.pr_body`                   | Installed Codenip index and pinned assignment on the Sol coordinator route                                                      |
| `codenip-rule`                                                    | A focused question in `prompt`; coordinator supplies `inputs.rule` and `inputs.review_files`                                | A single installed rule and pinned assignment on the Luna worker route                                                          |
| `independent-design`                                              | `inputs.review_files` for assignment; `reason`, sourced `requirements`, and optional `constraints`, `non_goals`, `unknowns` | Base snapshot and structured design inputs only; the required caller `prompt`, author paths and head metadata are not forwarded |
| `ci-analysis`                                                     | A focused `prompt`; `inputs.fingerprint` from `ci-refresh`                                                                  | The prompt and the service-refreshed, frozen CI snapshot                                                                        |

Other investigator/test-audit `inputs` are rejected rather than silently stored; put contract sources, evidence and constraints in the prompt. The service keeps scope and reference manifests as task metadata and renders only the fields each role should see. Child roles start with their own conversation. Include applicable contracts as task input without transferring implementation hints to an independent designer.

For broader changes the parent can ask separate investigators about redundancy, repository conventions or [design alternatives](src/nyanpasu_github_reviewer/instructions/design-comparison.md). The [example configuration](../../examples/config.toml) routes `github_reviewer.redundancy-review`, `github_reviewer.convention-review` and `test-audit` to Codex `gpt-6-luna/high`, independently of the parent and independent designer. The parent reconciles their evidence. Approval depends on coverage. Simplification suggestions are optional.

The [shared review instructions](src/nyanpasu_github_reviewer/instructions/review-testing.md) require static review for the parent and all review subtasks. Reviewers read code, tests and existing CI evidence. They must never execute project code, run or collect tests, build, lint, format, type-check, run experiments or trigger CI. Shell permissions remain unchanged.

One review tree consumes one `runtime.concurrency` slot, including while the root waits. With this limit set to 1, other root reviews wait for the entire tree, including asynchronous deep review, to finish. Each active reviewer, coordinator and rule worker also uses one shared `runtime.turn_concurrency` slot. A parent releases its turn slot while waiting for children. New events for the same PR remain serialized to protect its workspace. A resumed parent rechecks the head before using old evidence or publishing.

### Improvement suggestions

[Codenip](../../DEPENDENCIES/codenip.md) is enabled by the installed `codenip_skill` path and explicit model routes. For a new or changed diff, Sol selects up to eight relevant rules from the installed catalog and calls `codenip-dispatch` to freeze and queue them. It can select none. One Luna child per selected rule decides applicability. Before publishing, the reviewer checks the proposed change against a real use and keeps the rule marker, such as `[TST002]`.

The reviewer posts production code suggestions inline on the affected diff, including optional improvements and requests for confirmation. A fix belongs in the discussion of the issue it addresses. Standalone simplifications are nonblocking P2 or P3 findings. The dashboard links to each discussion from **审查发现**. Only test suggestions have a separate **改进建议（非阻塞）** section.

### CI follow-ups

Code review starts on PR activity and does not wait for CI to finish. An independent loop checks up to three open PRs at a time. After each scan it sleeps for `ci_poll_interval_seconds` (default 120 seconds, 0 disables CI polling). It does not depend on a new commit, comment, or PR `updated_at` change. A newly completed failure or a change that removes/replaces a recorded failure queues a CI-only follow-up in the same PR context. Queued, running, successful, and unchanged checks do not create follow-ups. Checks on the current head and its current merge-test commit are associated with the PR, including fork PRs; Actions run attempts distinguish reruns at the same head. Failed GitHub reads preserve the previous observation.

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

A reviewer added to an existing session updates its scope without triggering a new memory lookup. At the start of a new session, the main agent and Codenip coordinator can receive relevant historical checks within their own memory budgets, capped at 750 and 360 UTF-8 bytes respectively. The usual limit is three checks. For larger request lists, additional reviewers can supply one each within the same byte cap. When full checks would crowd out another requested reviewer, the service uses the short subject and keeps the applicability condition when space allows. A check needs a matching whole topic or the exact path of a cited comment before ranking. When reviewers are pending, only their matching checks qualify. A newly requested reviewer gets priority and each matching reviewer gets a first choice before another gets a second. Without requests, checks require evidence from at least two distinct PRs. If no history matches, the review proceeds normally. Nyanpasu makes its own assessment and cannot approve or comment on another reviewer’s behalf.

To explicitly request a review, include `/review` in a PR comment, inline review comment, or review body, just like mentioning the configured `@github_login`. The command is case-insensitive and must be a standalone token (for example, `please /review`); strings such as `/reviewer`, `docs/review`, and `https://example.com/review` do not match. Mentions and commands on Markdown blockquote lines do not trigger a review. A direct request outside a quote retains the full comment for context. New and edited comments are supported through both webhooks and polling. Comments and reviews authored by the configured agent itself are ignored.

Manual plugin commands:

```bash
uv run nyanpasu-github-reviewer poll --once
uv run nyanpasu-github-reviewer poll
uv run nyanpasu-github-reviewer review owner/repo 123
```

The poller combines repository events, PR state polling, and PR timeline polling into one event journal. The first run records cursors and snapshots. Later runs compare PR state and process timeline events after those cursors. Already journaled events and already admitted logical events are skipped across webhooks and polling.

During continuous polling, PR discovery sleeps for `poll_interval_seconds` after each scan and runs independently of CI. Both scans wake a single dispatcher as soon as they commit a new event. At the start of each PR scan the dispatcher also checks for pending work, including deferred events. A positive `poll_max_events_per_cycle` caps accepted events across all repositories and wakeups until the next PR scan. The default of 0 allows unlimited submissions. The one-shot command still collects both sources before dispatching each repository's events.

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

Use `review-dashboard` without arguments to read the verified board. Use the same tool to preview or publish changes. The service uses the bundled [profile](src/nyanpasu_github_reviewer/templates/boards.toml), [template](src/nyanpasu_github_reviewer/templates/review.md.j2) and [schema](src/nyanpasu_github_reviewer/templates/review.schema.json). Create with [review data](src/nyanpasu_github_reviewer/templates/review.example.json). A small PR may need only `{"data":{"status":"approved","summary":"Removed blank lines after docstrings."}}`. The service fills the source and disclosure and starts with empty findings when omitted. For updates, pass the observed revision, pinned inventory ID and only the changed fields.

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

This preserves F5’s discussion and clears the optional test suggestions. Supply new findings in full, existing findings by changed field, and `review_focus` by changed section. Other fields replace their whole value. Use `null` to remove optional fields. Omit `similar_prs` when no lookup is needed. Use `[]` for a completed search without matches and `null` for an unavailable search.

The service reads the verified slate and sends RFC 6902 operations to gh-slate with `--patch` and `--if-revision`. gh-slate validates the profile and size limits and verifies the written comment. Set `preview` to true to inspect the diff without publishing. A conflict requires a fresh read. Dedicated CI follow-ups update only CI and preserve the reviewed source and embedded definition. Restart the service after upgrading the reviewer package.

Include `review_focus` only where it helps. Use `interfaces` for public changes with their exact names, impact and source. For module relationships, supply raw Mermaid in `architecture_diagram`. The template adds the code fence. No other focus fields are required.

```json
{ "review_focus": { "architecture_diagram": "flowchart LR\n  Watcher --> Store" } }
```

For written notes, `architecture` and `other` accept text or ordered `parts` with named links as in the example. A review update clears obsolete generated images and interface entries while preserving manual entries. Completed reviews retire progress stages and keep the original discussion links. Resolve pending, running or incomplete stages before finishing.

The optional **CI 异常** table appears only while current failures exist. It shows their check version, job links, cause or uncertainty, evidence, and next steps. CI has its own source SHA and execution identities; adding, updating, or removing the section leaves existing review conclusions and coverage intact. No failures means no CI section, including after recovery or replacement by a new commit. If CI fails before a review dashboard exists, a `not_reviewed` dashboard records only the observed head/base and pending stages; it cannot claim coverage, findings, or approval. A later code review supplies the full pinned inventory. Recovery removes the CI section without deleting the review dashboard.

Standalone simplifications use `kind: simplification` and the canonical discussion link. The optional `simplification.tests` table shows verified proposals under `recommended`, summarizes unfinished checks, and hides retain-only decisions under `completed`. Before the next warranted code review update, check older production suggestions against existing discussions. That update removes `simplification.production` while preserving finding IDs, links and test records. CI-only updates keep the embedded definition. Do not reopen reviews just to migrate the display.

**TODO:** After all persisted dashboard findings using legacy P0 have been migrated to P1, remove P0 from the schema and template mapping.

Preview the bundled example from the repository root without writing to GitHub:

```bash
gh-slate render nyanpasu-review \
  --config packages/nyanpasu-github-reviewer/src/nyanpasu_github_reviewer/templates/boards.toml \
  --profile review \
  --data packages/nyanpasu-github-reviewer/src/nyanpasu_github_reviewer/templates/review.example.json
```

Publish the outcome on the dashboard. Update progress earlier when it helps reviewers. After earlier review and publication are verified complete, automatic follow-ups with no new code, evidence, finding status, decision, or explicit request leave it unchanged. `dry_run = true` or `post_reviews = false` prohibits all GitHub writes, including draft management and dashboard updates. Comments authored by the bot are ignored by event handling, preventing self-triggered review tasks.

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
