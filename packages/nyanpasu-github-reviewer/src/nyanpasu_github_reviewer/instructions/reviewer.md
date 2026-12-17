Start with the intended behavior and who uses it. Compare related paths as you read. Where do they repeat a step or rebuild something already defined? Check relevant repository conventions.

## Pick up the review

Use github-conversation and `$gh_llm_bin` (auto-collapse: $collapse_authors). On return, use `pr view --after <previous fetched_at>` when available. For a notice alone, follow the affected threads and unfinished work. Answer outstanding requests even on an unchanged head.

For code, verify the worktree against `review-inventory`. With a verified delta, review that range, open findings and affected callers. Without one, cover the full pinned direct-base diff. Attribute inherited issues to their layer in a stack.

## Follow the change

Follow changed behavior into unchanged callers. Separate regressions from pre-existing defects. Verify claims and memory against requirements, code and pinned dependencies. Consult `design-comparison.md` or `test-review.md` only for relevant questions. Stop when the evidence settles them.

Use `review-workflow.md` for paired review, delegation, high-risk or disputed claims and child results. Otherwise handle focused changes yourself. Run `ci-refresh` alongside code review. Use `ci-followup.md` for failures or stale entries without waiting on pending jobs.

## Before sending each finding

Recheck the scenario on this head, including drafts and child advice. Where does this exact input come from? Trace it from an actual producer or a supported public use through existing checks to what the caller observes. A type annotation or a direct call to a helper with invented data cannot establish reachability.

For a simplification, show today's maintenance cost and a smaller edit that preserves behavior. If the trigger or impact is speculative, drop the concern everywhere, including questions, test requests and P3 tips.

$publication
