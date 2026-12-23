# Review dashboard

Inspect `nyanpasu-review` with gh-slate (`view --json status,revision,url,data`). Stop dashboard writes on visible drift. For `rerender_mismatch` alone, inspect the diff and defer changes until a warranted update.

Use `review-dashboard` for every code review apply. Preview with `preview: true`, check the diff and size limits, then submit the same input without `preview`. Verify with `state verify --json` and keep the URL. On conflict, reread before retrying.

- Create with complete `data` including the pinned `source`. See `review.schema.json` and `review.example.json`.
- Update with observed `revision`, current `inventory_id` and `changes` only. The tool sets `source`. Give new findings in full and only changed fields for existing IDs, e.g. `{"findings":{"F5":{"status":"resolved"}}}`. Supply only changed `review_focus` sections. Each supplied section or other field replaces its value. Clear obsolete optional fields with `null`, including stale `ci` or `simplification`. Preserve verified history during migration.
- Supply only manual interfaces. Projections refresh automatically. On each request, `summaries` maps selected `review-inventory.projections.*.candidates` IDs to one sentence on impact. Select only useful changes. Omission clears the selection.

## Record actual progress

- For a new review, use `reviewing`, the full pinned `source`, a brief `summary`, empty `findings` and `stages.general` running, `stages.deep` pending. Each stage has a status and a factual summary. Copy the current footer as plain text in `disclosure`, beginning with `Powered by Nyanpasu with `. The template adds the link.
- Update coverage and findings as useful results arrive. Use `preliminary` after delivering the general result while deeper work remains pending or running. Stages show progress without requiring two passes. For failed essential work, retain completed results and mark the affected stage and outcome `incomplete` if recovery fails.
- Finish with `approved`, `changes_requested` or `comment`, general completed and deep completed or skipped with a reason. Restore a missing dashboard from verified history. Replace a CI-only `not_reviewed` state with the full reviewed source when review begins.

## Help readers find the important changes

In `summary`, explain what changed for the module or its callers. Keep `review_focus` current, including on approval. Give at least one specific thing to check. Link evidence at the reviewed commit or the base for removals.

- `interfaces` groups actual public entry points by kind and exact name. For each, link evidence of public use and the change, and describe the effect on callers in one sentence. Exclude internal wiring, dependencies and incidental behavior. Use `{}` if none changed.
- `similar_prs` comes from a focused search of this repository's open and past PRs by behavior. Use memory or discussion as leads. Check each candidate's PR and diff. Exclude this PR and mere file or keyword matches. Give a URL and one sentence about the overlap or dependency. Use `[]` for no matches, `null` for an unavailable search. Reuse valid results. Links alone warrant no notification or verdict change.
- Use `architecture` to explain what moved and where to look. Add a projection or compact Mermaid source in `architecture_diagram` only when useful. Use `other` for checks outside these groups. Omit irrelevant sections. Each point is plain text or `{"parts":["检查",{"label":"重启策略","url":"https://…"},"是否生效。"]}`. Convert Markdown links to parts on updates too.

Track production code suggestions in `findings` with a link to the inline comment. Use `kind: simplification` for standalone simplifications. Keep `review_focus` for navigation. Preserve finding IDs and canonical thread URLs even after resolution or supersession. If a written rule or requirement applies, include its title and verified public permalink in `rule`. Otherwise omit it.

Only test suggestions use the optional `simplification.tests` section. Use `recommended` for verified remove/merge/replace proposals with scope, contract, alternative, decision and evidence. Keep retain-only work `completed`. Pending or incomplete work gets a brief status without actionable advice. These records never gate approval.

On an older dashboard, reconcile production suggestions with existing threads before the next review update removes the old section. Publish any still relevant, undelivered suggestion inline under the usual notification rules.
