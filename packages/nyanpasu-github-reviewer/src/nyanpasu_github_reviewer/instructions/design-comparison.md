# Would the smaller change work?

Name the responsibility and find who relies on it. Compare what the simpler version actually does for those callers. Choose the comparison that matters here.

- For repeated checks, compare inputs and error behavior at each boundary. A parser may already guarantee what an internal helper checks again.
- For parallel state, trace the source of truth through updates, retries and recovery. Can callers derive the value at the right time?
- For adapters or older paths, check external protocols, supported versions and persisted data before removing them.
- For a convention, find its source or comparable code doing the same job. Explain what diverges and why that matters here. Leave formatting to tooling.

Recommend a specific deletion, merge, reuse or alignment only with evidence it preserves the contract. A smaller example alone cannot establish that a production layer is redundant.

## Independent comparison

For `independent-design`, add `inputs.reason` and `inputs.requirements` (a list of objects with `text`, `source`, and `provenance` of `explicit`, `base-contract` or `inferred`). Optional lists are `constraints`, `non_goals` and `unknowns`. The child receives these requirements and the pinned base. Withhold author code, tests and implementation hints until its artifacts are frozen. Disclose prior exposure.

Check the manifest, independence and evidence. Reuse only for the same base, requirements and constraints. Compare how the designs handle actual callers and failures. A difference is a question to resolve against the contract.
