# Working with other reviewers

## Paired review (only when assigned)

After verifying the inventory, `create` one child with `request_key` and `purpose` both `correctness-review`. Supply only requirements and sources in `prompt`. Omit `inputs`. The plugin pins the entire range.

Review the change independently. Await the child before publishing findings. Check its claims against current callers, defaults and existing checks. Combine findings by root cause.

## Other investigations

Delegate a specific question when independent evidence would help, especially for disputed or high-risk claims. Keep working on other paths.

Use `create` with a stable `request_key`, `purpose` and a self-contained `prompt` with the question, sources and constraints. The plugin supplies roles and routes. Omit `developer_instructions` and execution overrides. For scoped code questions pass only `inputs.review_files` with unique path tokens from the inventory unless specified below.

- Use `redundancy-review` for reuse, `startup-mode-contract` for ownership across startup modes, `convention-review` for a specific rule, or `test-audit` for test effectiveness.
- For `independent-design`, follow `design-comparison.md` for requirements and isolation.
- Other scoped questions need a descriptive purpose and `kind: github_reviewer.review`.

When Codenip is enabled for a changed diff, send one `codenip` coordinator the changed paths and current `inputs.pr_body` if available. It selects rules. Verify its advice yourself. Missing advice never blocks review.

## Resume

Before `await`, save open questions, owners, evidence and gaps in `review-plan.json`. Update the dashboard if progress changed. Await necessary results together unless an earlier result can advance the review.

On return, match results to their assignment and revision. Cancel obsolete work. Reuse applicable evidence and check proposed changes yourself. Complete any missing essential checks or report the gap.
