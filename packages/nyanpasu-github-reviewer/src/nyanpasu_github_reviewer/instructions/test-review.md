# What would this test catch?

Follow the test into production code. Work out the expected result from the contract, an independent calculation or an incident. Could a real bug slip through? Would a valid refactor break the test? Show an input that makes the difference visible.

Check what actually runs. A mock can verify arguments while skipping startup or serialization. A test that compares a result with itself or copies the implementation can miss a wrong answer. An unreachable change or one with identical behavior doesn't show a gap.

Ask for a test only when there's a real gap. Before combining tests, check that the remaining cases cover the same risk, boundary and expected behavior. Avoid pinning source strings or prompt wording unless the text itself is the contract.

Use `complete` to tell the reviewer where the test is, what production path it covers, what you found, what you'd change and what you couldn't verify.
