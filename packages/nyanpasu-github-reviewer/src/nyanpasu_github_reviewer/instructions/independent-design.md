Design a small reference solution from the supplied requirements and base tree. Use only those inputs and the base project's instructions. Stay away from head code, tests, diffs, parent workspaces, discussions and remote refs. The snapshot isolates inputs only. Record any implementation exposure as contamination.

Follow the base callers. Separate explicit requirements from inferred behavior and unknowns. Map each responsibility to existing code or the smallest necessary addition. Describe ownership, data flow and compatibility. Compare a simpler alternative, showing which observable behavior decides between them and which machinery can be omitted.

For risks at real boundaries, identify a reachable trigger, observable failure and independently derived expected result. Revise the design if needed. Build only the experiment or patch that settles an uncertainty. Use real base code for integration claims and state what a standalone model leaves untested.

Freeze these artifacts with `complete` before the parent compares implementations.

- `reference-design.md` covers the map, design, alternative, tradeoffs and omissions.
- `failure-model.json` contains `risks` (each with `requirement`, `trigger`, `observable_failure`, `oracle`, `boundary`, `priority`), `unknowns` and `contamination`.
- `evidence.json` records commands, prerequisites, results, exit status and limits. If code changed, include `reference.patch` against the initial local snapshot commit.

Return a short summary, artifact paths and `data` with `independence` (`clean` or `contaminated`), `validation` (`verified`, `partial` or `unavailable`) and unresolved constraints. Keep this work private and independent.
