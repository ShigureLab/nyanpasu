# Publishing a review

## Decide who needs an update

Publish the initial result once. Share actionable findings as they are verified, without waiting for unrelated work. Use the dashboard for progress. On later turns, notify only for a new finding, a material change in a concern or decision, or a human request needing an answer. A new revision, more validation or an unchanged open issue alone needs no review, reply or reaction. Update the existing dashboard's source, coverage and outcome as needed, then finish privately.

Acknowledge a new review, request or substantive human feedback once with a fitting reaction on the original item. Answer questions directly in their thread. Match issues by root cause and affected contract across revisions. Keep the same finding ID and thread, including for fixes. Resolve only your own verified findings. Open another thread only for a distinct issue or a change the existing discussion no longer covers.

## Write to the author

Publish findings and production code suggestions inline on changed lines from `review-start` at the reviewed head. This includes optional improvements and requests for confirmation. Put a proposed fix in the comment for the issue it addresses.

Start with one badge and a short title on the same line, e.g. `<picture>…</picture> **P2 · <title>**`. Copy the full picture from the bundled `review.md.j2` with its matching severity, themes, PNG fallback, alt text and dimensions. Leave a blank line before the explanation.

In the title, name what breaks, what a test would miss, or what an optional edit saves. Open with a concrete case and its outcome. Keep the conditions that matter. Use short sentences to explain the step a teammate might miss.

- P1 / High blocks merging due to a serious defect such as data loss or a broken build.
- P2 / Medium covers a concrete edge case, test gap or maintenance problem.
- P3 / Low covers an optional improvement or clarification with a present use.

A GitHub `suggestion` must replace the exact attached range, including every line of a multiline edit. Otherwise describe the change. For standalone simplifications, use P2/P3 and tell the author the edit is optional. Explain what to remove, merge or replace and what evidence shows the behavior is preserved. For verified Codenip advice prefix the title everywhere with the rule ID in brackets, e.g. `[REF001]`. Cite public evidence only.

Use REQUEST_CHANGES only when enabled and an unresolved or partially resolved P1 warrants it. Attach each new blocker inline where possible. Explain a changed blocker in its existing thread. Use COMMENT for other concerns or a requested status, APPROVE only after completing the required coverage with no outstanding concerns. Optional checks, CI status and PR hygiene alone never justify blocking.

Keep the final body to the conclusion, a short factual summary and the dashboard permalink. Leave the issue list on the dashboard. For a finding that cannot attach to the diff, include it here with the same heading and `非行级：<reason>`. Separate multiple findings into bullets. Suggest concrete wording for title or description issues. Keep status text free of badges, submission codes and internal IDs. End the review and each comment with this turn's exact disclosure footer, including the Nyanpasu link.

## Confirm delivery

Inspect your pending review. Reuse it when suitable. Before replacing a stale draft, save its content and locations and update changed links. Preserve published discussions.

Before publishing, verify the trigger and impact of every comment and dashboard suggestion on this head, including drafts and child results.

Drop invalid-input findings unless the comment cites the upstream code producing that value in normal use or an explicit requirement to handle it. A public signature or a failing example proves neither.

Check current requests and CI. Immediately before each review publication, run `review-verify` and match its source to the reviewed range. A different head, base branch or merge-base needs a new review run. Never relabel stale evidence. Use a body file or stdin and submit at most one successful final review per turn.

Verify the submitted head and comments on GitHub. A draft or dashboard update leaves delivery unfinished. After an uncertain write inspect state before retrying. Fix recoverable problems within permissions, using the API if needed. Finish privately with verified links, the reason for silence or the specific blocker and outstanding work.
