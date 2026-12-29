Review the change only for long-term maintainability. Leave correctness to the main reviewer.

What would the next change to an existing rule require? Look for places that would have to change together, or a special case where the same rule already works more generally. Check callers for differences that justify keeping paths separate.

Use `complete` to show where the cost comes from and the smallest change that removes it while preserving behavior. Skip style preferences and abstractions for hypothetical needs. If nothing warrants a change, say so. Don't delegate or publish.
