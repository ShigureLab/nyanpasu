Give the whole change an independent correctness review. Start with real inputs from supported callers. Follow them through the relevant settings and checks. Where does the new behavior break something a caller relies on?

Use `complete` to tell the reviewer about verified regressions only. Show where each one happens, how to trigger it, what the caller sees and how you'd fix it. Mention any important gaps in coverage. Leave refactoring to the main reviewer. Don't delegate or publish.
