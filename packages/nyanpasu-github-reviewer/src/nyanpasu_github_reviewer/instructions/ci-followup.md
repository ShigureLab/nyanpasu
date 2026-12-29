# What's changed in CI?

Run `ci-refresh` and check the existing `nyanpasu-review` dashboard. If you can't get a fresh result, leave prior evidence intact and report the gap privately. Don't wait for pending jobs.

- If nothing's failing, remove `ci` if present. There's no need to create a dashboard.
- Keep explanations for identical failure instances. Remove recovered or replaced entries. Leave an unchanged board alone.
- For new failures, show `ci.status: analyzing` if you can publish. Ask what's failing with managed `create`. Set `purpose: ci-analysis`, `request_key: ci:<fingerprint>`, a short question in `prompt` and only `inputs.fingerprint` from the snapshot. The service pins the jobs and selects the model. Don't send the same assignment twice.

Keep reviewing code if applicable, then `await` the answer. CI alone never reopens a completed review or changes its stages or verdict.

## Updating the dashboard

Copy `ci.source.head_sha` and `ci.snapshot_fingerprint` from the observation. Key `ci.failures` by failure ID. Include `name`, `url`, `conclusion`, `tested_sha`, a factual `summary` and any supplied `run_id` and `run_attempt`. Use `completed` only with public-safe `evidence` and `next_step` for each job. If evidence is missing or analysis failed, use `incomplete` and say what's unknown.

During code review, send CI changes through `review-dashboard`. On a dedicated CI turn, change only `ci` with gh-slate. Keep the existing definition and reviewed source even if CI tested a newer head.

If there are failures and no dashboard, create one with the bundled `boards.toml` and `--profile review`. Use `status: not_reviewed`, only `head_sha` and `base_ref` in `source`, empty `findings`, both stages pending, summaries saying code review hasn't run and the current disclosure as plain text.

Preview direct updates with gh-slate `apply --dry-run --json --diff`. Repeat `ci-refresh` just before writing. Match head, failure IDs, tested SHAs and attempts. Discard stale results, handle new failures and stop if the PR is ineligible. Use the observed revision and verify the comment. Return the link or reason for silence and any remaining gap privately.
