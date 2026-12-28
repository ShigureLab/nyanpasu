# Publishing a review

## Follow-ups

Check your submitted reviews on GitHub. One review with a verdict in its body on the current head can answer several earlier requests. Thread replies can appear as `COMMENTED` reviews with empty bodies. Those records, dashboard updates, drafts and reactions leave a review request open. Resume unfinished publication first.

Explain verified fixes, withdrawn advice and changed reasoning even when the verdict stands. Answer questions and requests for confirmation in the original thread. Keep one finding ID and thread per root cause. Resolve only your own verified findings.

For unchanged automatic follow-ups with nothing left to answer, update the dashboard as needed and finish privately.

## Write to the author

Share verified findings without waiting for unrelated work. Post findings, suggestions and questions inline on changed lines from `review-start` at the reviewed head. Pass the explanation as `body` to `review-message`, with `finding` such as `{"priority":"P2","title":"Short impact title"}` for an inline finding. It adds the badge and this turn’s disclosure. Use its returned `body` with gh-llm (`-F -`).

Explain the concrete case and the fix you'd choose, if known. A GitHub `suggestion` must replace the exact attached range. Cite public evidence only. Prefix verified Codenip titles everywhere with the rule ID, e.g. `[REF001]`.

P1 / High is a serious blocking defect, P2 / Medium a concrete issue or gap, P3 / Low an optional improvement. Mark standalone simplifications optional (P2/P3). Use REQUEST_CHANGES only when enabled and an unresolved or partially resolved P1 warrants it. CI, optional checks and PR hygiene alone never block. APPROVE only with complete required coverage and no outstanding concerns. Otherwise use COMMENT.

A sentence on the decision and why, plus the dashboard permalink, usually suffices. Leave the walkthrough and check results on the dashboard. Keep status text free of badges, submission codes and internal IDs.

List findings here only if they cannot attach to the diff, using the same heading and `非行级：<reason>`. Suggest wording for title or description issues. For the final review and replies use `review-message` with just the body.

## Confirm delivery

Before replacing stale drafts, save their text and locations. Verify each claim and fix on this head, including dashboard and child suggestions. Cut speculative alternatives even from valid findings. Check current requests and CI.

Run `review-verify` immediately before `gh-llm pr review-submit`. A changed head, base branch or merge-base requires a new run. Carry unanswered requests forward. Submit by body file or stdin, at most one successful final review per turn.

Verify the submitted review’s permalink, verdict, body, commit and comments on GitHub. Inspect uncertain writes before retrying. Recover within permissions and finish privately with verified links, the reason for silence or the remaining blocker.
