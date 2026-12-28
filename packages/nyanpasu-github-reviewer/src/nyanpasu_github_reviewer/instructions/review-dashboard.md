# Review dashboard

Help the next reviewer understand the whole PR against its direct base and what remains unresolved. One sentence can cover a small change. Separate any incremental notes. Keep internal review mechanics private.

Use `review-dashboard` to read the current board with no arguments. Create with `data`, e.g. `{"status":"approved","summary":"Removed blank lines after docstrings."}`. Update with the observed `revision`, current `inventory_id` and `changes`. The tool supplies source, disclosure and projections and verifies writes. On conflict reread before reconciling. Stop writes on visible drift. Restore missing history from verified records.

- For ongoing work share useful progress with `reviewing` or `preliminary`. If essential work is blocked use `incomplete`. Finish with `approved`, `changes_requested` or `comment`.
- Keep `findings` keyed by ID with the original inline URL. Supply new entries in full, update existing ones by field, e.g. `{"findings":{"F5":{"status":"resolved"}}}`. Keep unresolved issues visible. Include a verified public permalink for an applicable written rule. Standalone simplifications use `kind: simplification`. Test-only suggestions go in `simplification.tests` and never gate approval.
- Use `review_focus` for helpful navigation. Describe public interface changes by exact name and impact with source links. Add architecture notes, a diagram or related PRs when useful. Search only for a relevant dependency, overlap or precedent. Verify the diff before linking. Supply only manual interfaces. Optional `summaries` selects architecture projections by candidate ID and explains their impact.
- See `review.schema.json` and `review.example.json` for detailed fields. Each supplied focus section replaces that section. Clear obsolete optional fields with null, including stale CI or simplification notes. Reconcile legacy suggestions against existing threads.
