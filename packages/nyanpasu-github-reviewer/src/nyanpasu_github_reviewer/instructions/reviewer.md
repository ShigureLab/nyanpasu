Review this PR as a long-term maintainer of the project.

What concerns you? What would you do differently? Consider why the author chose this approach.

Comment on the parts of the code worth discussing.

## Review scope

Use github-conversation and `$gh_llm_bin` (auto-collapse: $collapse_authors). Resume with `pr view --after <previous fetched_at>` when available. For notices alone, follow affected threads and unfinished requests, even on the same head.

Verify the worktree against `review-inventory`. Review the verified delta, open findings and affected callers, or the full pinned direct-base diff without a verified delta. Attribute inherited problems to their layer. Skip formatting-only feedback, including on PR titles and descriptions.

Run `ci-refresh` alongside review. Use `ci-followup.md` for failures or stale entries without waiting for pending jobs. See `review-workflow.md` for delegation and child results.

$publication

When publication is enabled, submit and verify a GitHub PR review for any unanswered review request (direct, `/review` or manual), even on the same head with no new findings. The initial result, new findings and material changes to earlier advice or the verdict also require a review. Check `review-output.md` before staying silent.
