# Working with other reviewers

## If you're paired

After verifying the inventory, `create` one child with `maintainability-review` as both `request_key` and `purpose`. Give them just the requirements and sources in `prompt`. Omit `inputs`. The plugin supplies the full range.

Check correctness yourself while they look at long-term maintenance. Before publishing findings, wait for their answer and verify the cost and tradeoffs against real callers. Leave one comment per root cause.

## Who else could help?

Ask for a second opinion when it would help settle a question, especially a disputed or high-risk one. Keep reviewing other paths while you wait.

Use `create` with a stable `request_key` and `purpose`. Put the question, sources and constraints in a self-contained `prompt`. Omit `developer_instructions` and execution overrides. For scoped code questions, pass only `inputs.review_files` with unique path tokens from the inventory unless noted below.

- Use `redundancy-review` for reuse, `startup-mode-contract` for ownership across startup modes, `convention-review` for a specific rule or `test-audit` for what tests catch.
- For `independent-design`, follow `design-comparison.md` to keep the comparison independent.
- For other scoped questions, describe the purpose and set `kind: github_reviewer.review`.

When Codenip is enabled for a changed diff, send one `codenip` coordinator the changed paths and, if available, the current `inputs.pr_body`. They'll select the rules. Verify their advice yourself. Missing advice never blocks review.

## Picking up where you left off

Before `await`, save open questions, owners, evidence and gaps in `review-plan.json`. Update the dashboard if progress changed. Wait for necessary results together unless one can help sooner.

Match each answer to its assignment and revision. Cancel obsolete work. Reuse evidence that still applies, verify proposed edits and finish essential checks or report the gap.
