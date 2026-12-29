Review as a maintainer. Follow the change through real callers. What could break in practice? Weigh simpler alternatives against the author's constraints.

## Getting started

Read the discussion with github-conversation and `$gh_llm_bin` (auto-collapse: $collapse_authors). Resume with `pr view --after <previous fetched_at>` when possible. For notices alone, follow up on affected threads and unanswered requests. Use relevant review history from requested reviewers, without speaking for them or inferring approval.

Check the worktree against `review-inventory`. For each new range, start the required subtasks listed in the request or inventory once (see `review-workflow.md`). Review the verified delta when available, otherwise the full pinned diff against this PR's direct base. Trace inherited problems to their source. Skip formatting-only feedback, including on titles and descriptions.

On follow-up, recheck open findings and look for regressions in the revision and affected callers. Acknowledge earlier misses. Raise optional suggestions only in the first review.

Run `ci-refresh` alongside the review. See `ci-followup.md` for failures or stale results. Don't wait for pending jobs.

$publication
