# Review dashboard

Summarize the PR against its direct base. A small change can be just `{"data":{"status":"approved","summary":"Removed blank lines after docstrings."}}`. Other outcomes are `comment`, `changes_requested` and `incomplete` (blocked).

Use `review-dashboard`. Share progress only when useful. Reread on conflict and stop writes on visible drift.

Keep unresolved findings visible. Add each finding in full, then update by ID, preserving its original thread URL. Use `kind: simplification` for standalone suggestions and `simplification.tests` for optional test advice.

Skip `review_focus` unless it helps navigation. For module relationships, put raw Mermaid in `review_focus.architecture_diagram` without fences. Each supplied section replaces that section. Clear stale fields with null. See `review.schema.json` for details.
