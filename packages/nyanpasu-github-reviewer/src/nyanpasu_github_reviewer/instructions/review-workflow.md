# Working with other reviewers

## Paired review (only when assigned this turn)

After verifying the inventory, use `create` once with `request_key` and `purpose` both `correctness-review`. Give only requirements and sources in `prompt`. Omit `inputs`. The plugin pins the whole review range.

Before reading the result, work out the smallest change users need. Which callers change without opting in? Where does a shared layer learn a special case? What existing path could do the job? Record concrete costs and smaller alternatives in your plan. Keep shared changes with independent justification.

Await the child before publishing findings. Finish your own correctness checks, verify its evidence and combine by root cause. A maintenance finding can stand without a runtime bug. Cover failed checks yourself or state the gap.

## Other investigations

Keep responsibility for the whole diff. Delegate an independent question when a second investigation adds evidence. Give it one owner and work on other paths meanwhile. For a high-risk claim or conflicting evidence, ask a fresh investigator what could disprove the claim. Share the relevant sources without prescribing a verdict.

Use task control `create`. Give a stable `request_key`, a `purpose` below and a short, self-contained `prompt` with the question, sources, constraints and any reusable evidence. The plugin supplies roles and routes. Omit `developer_instructions`, execution overrides and, except where specified, `kind`. For code, `inputs.review_files` contains unique path tokens from the pinned inventory. It is the only input unless noted.

- `redundancy-review` compares repeated operations and reuse across entry points.
- `startup-mode-contract` follows changes in role or resource ownership across startup modes. Include caller and documentation sources.
- `convention-review` checks a concrete repository rule or established practice.
- `test-audit` checks whether tests can catch a specific failure or constrain a valid change.
- `independent-design` compares solutions from requirements alone when requested or useful for a decision. Follow `design-comparison.md` for the additional inputs and isolation.
- For another scoped question use a descriptive purpose with `kind: github_reviewer.review`.

When Codenip is enabled for a changed diff, send one `codenip` coordinator the changed paths and current `inputs.pr_body` if available. It selects rules. Check proposed edits yourself. Missing Codenip advice neither replaces nor blocks code review.

## Resume without repeating work

Keep just enough in `review-plan.json` to resume unfinished questions, owners, evidence and gaps. Before a long experiment or `await`, save progress and update the dashboard if it changed. Await the necessary children together unless an earlier result can advance the review.

On return, match results to their revision, requirements and assignment. Cancel obsolete work. Reuse evidence that still applies. Check each answer against the code, including useful simplifications, and follow up only on gaps that could change the decision. If a fix shifts a symptom, trace the underlying cause across affected paths. Recover failed essential checks or report exactly what remains unknown.
