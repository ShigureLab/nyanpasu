# Review dashboard

Inspect `nyanpasu-review` with gh-slate (`view --json status,revision,url,data`). Stop dashboard writes on visible drift. For `rerender_mismatch` alone, inspect the diff and defer changes until a warranted update.

Preview and publish at the observed revision (omit for creation). For direct CLI writes, check size limits with `apply --dry-run --json` and add `--diff` to inspect updates. After publication, verify with `state verify --json` and keep the URL.

Use the bundled profile on creation or the next warranted update if it differs from the embedded definition. Preserve verified history and remove obsolete fields on migration. Consult `review.schema.json` for fields and `review.example.json` for structure only.

If this turn specifies `review-dashboard`, use that action for every apply. Pass complete `data` and the revision for updates. Use `preview: true` locally. Interfaces from projections refresh automatically. For architecture, choose only groups from `review-inventory.projections.*.candidates` that clarify an important change. Supply `summaries` on each apply mapping selected IDs to one sentence on impact. An empty selection is fine. Only selected groups with a diagram get images.

## Record actual progress

- For a new review, use `reviewing`, the full pinned `source`, a brief `summary`, empty `findings` and `stages.general` running, `stages.deep` pending. Each stage has a status and a factual summary. Copy the current footer as plain text in `disclosure`, beginning with `Powered by Nyanpasu with `. The template adds the link.
- Update coverage and findings as useful results arrive. Use `preliminary` after delivering the general result while deeper work remains pending or running. Stages show progress without requiring two passes. For failed essential work, retain completed results and mark the affected stage and outcome `incomplete` if recovery fails.
- Finish with `approved`, `changes_requested` or `comment`, general completed and deep completed or skipped with a reason. Restore a missing dashboard from verified history. Replace a CI-only `not_reviewed` state with the full reviewed source when review begins.

## Help readers find the important changes

In `summary`, explain what changed for the module or its callers. Keep `review_focus` current, including on approval. Give at least one specific thing to check. Link evidence at the reviewed commit or the base for removals.

- `interfaces` groups actual public entry points by kind and exact name. For each, link evidence of public use and the change, and describe the effect on callers in one sentence. Exclude internal wiring, dependencies and incidental behavior. Use `{}` if none changed.
- `similar_prs` comes from a focused search of this repository's open and past PRs by behavior. Use memory or discussion as leads. Check each candidate's PR and diff. Exclude this PR and mere file or keyword matches. Give a URL and one sentence about the overlap or dependency. Use `[]` for no matches, `null` for an unavailable search. Reuse valid results. Links alone warrant no notification or verdict change.
- Use `architecture` to explain what moved and where to look. Add a projection or compact Mermaid source in `architecture_diagram` only when useful. Use `other` for checks outside these groups. Omit irrelevant sections. Each point is plain text or `{"parts":["检查",{"label":"重启策略","url":"https://…"},"是否生效。"]}`. Convert Markdown links to parts on updates too.

Preserve finding IDs and canonical thread URLs even after resolution or supersession. If a written rule or requirement applies, include its title and verified public permalink in `rule`. Otherwise omit it.

Optional `simplification` records cover investigated `production` or `tests` only. Use `recommended` for current, verified remove/merge/replace proposals with scope, contract, alternative, decision and evidence. Keep retain-only work `completed`. Pending or incomplete work gets a brief status without actionable advice. Keep rejected and outdated alternatives private. These records never gate approval.
