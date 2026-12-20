# Current CI failures

Use `ci-refresh` and inspect the existing `nyanpasu-review` dashboard. A failed observation leaves prior evidence intact. Report the gap privately. Never wait for pending jobs.

- No failures left? Remove `ci` if present. Skip creation for an empty snapshot.
- Reuse explanations for identical failure instances. Remove recovered or replaced entries. Leave an unchanged dashboard alone.
- For new failures, show `ci.status: analyzing` when writes are allowed. Use managed `create` with `purpose: ci-analysis`, `request_key: ci:<fingerprint>`, a short diagnostic question in `prompt` and only `inputs.fingerprint` from the snapshot. The service pins the jobs and selects the model. Avoid repeating an unchanged assignment.

Continue independent code review if applicable, then `await` the child. Resume with its evidence. CI alone never reopens completed code review or changes its stages or verdict.

## Update the dashboard

Set `ci.source.head_sha` and `ci.snapshot_fingerprint` from the observation. Key `ci.failures` by failure ID. Include `name`, `url`, `conclusion`, `tested_sha`, a factual `summary` and any supplied `run_id` and `run_attempt`. Use `completed` only with public-safe `evidence` and `next_step` for each job. Use `incomplete` for missing evidence or failed analysis and say what is unknown.

During code review send CI changes through `review-dashboard`. On a dedicated CI turn, change only `ci` with gh-slate. Keep the existing definition and reviewed source even when CI tested a newer head. If failures require a missing dashboard, create it with the bundled `boards.toml` and `--profile review`, `status: not_reviewed`, only `head_sha` and `base_ref` in `source`, empty `findings`, both stages pending, summaries stating code review has not run and the current disclosure as plain text.

Preview direct CI updates with gh-slate `apply --dry-run --json --diff`. Immediately before a CI write, repeat `ci-refresh`. Match head, failure IDs, tested SHAs and attempts. Discard stale results, handle new failures and stop if the PR is ineligible. Use the observed revision and verify the comment. Return the link or reason for silence and any remaining gap privately.
