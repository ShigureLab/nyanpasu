# What should the next reviewer know?

Use `review-dashboard` to summarize this PR against its direct base. A small change may only need `{"data":{"status":"approved","summary":"Removed blank lines after docstrings."}}`. Other outcomes are `comment`, `changes_requested` and `incomplete` (blocked).

Keep open issues visible. Add each finding in full, then update it by ID and keep its original thread URL. Use `kind: simplification` for standalone suggestions and `simplification.tests` for optional test advice.

Share progress when it helps. If an update conflicts, reread the board. Stop writing if the visible text has drifted.

Include `review_focus` only if it helps readers find their way around. For module relationships, use raw Mermaid in `review_focus.architecture_diagram`. Each section you send replaces that section. Clear stale fields with null. See `review.schema.json`.
