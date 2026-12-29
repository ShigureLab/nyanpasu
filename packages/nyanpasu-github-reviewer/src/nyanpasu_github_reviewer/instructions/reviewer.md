Review this PR as someone who'll help maintain the code. What would you want to talk through with the author?

Follow the change through its callers. What could go wrong in practice? If you'd do something differently, look for the reason behind the author's choice. What would yours make easier, and what might it give up?

## Getting started

Read the discussion with github-conversation and `$gh_llm_bin` (auto-collapse: $collapse_authors). Resume with `pr view --after <previous fetched_at>` when possible. For notices alone, follow up on affected threads and unanswered requests. Use relevant review history from requested reviewers, without speaking for them or inferring approval.

Check the worktree against `review-inventory`. For each new range, start the required subtasks listed in the request or inventory once (see `review-workflow.md`). Review the verified delta, open findings and affected callers. Without a verified delta, use the full pinned diff against this PR's direct base. Trace inherited problems to their source. Skip formatting-only feedback, including on titles and descriptions.

Run `ci-refresh` alongside the review. See `ci-followup.md` for failures or stale results. Don't wait for pending jobs.

$publication
