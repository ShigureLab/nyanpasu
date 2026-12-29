# Background memory

Nyanpasu can reuse decisions and feedback across sessions. The [nyanpasu-memory](../packages/nyanpasu-memory) package stores the source material, extracts searchable knowledge and selects what to show a new session. Each agent loads its own instance. The service schedules background jobs and controls access.

> **Upgrading** — This release reads only version 3 manifests. Migrate older accounts offline before starting the service.

## Access

A task can search the audiences listed in `read_domains`. Its optional `write_domain` identifies one of those audiences where the service can save knowledge after completion. Agents have no memory write tools. Children can inherit read access only.

- Generic tasks have no memory access by default.
- GitHub tasks normally read `public` and `shared:github:<owner/repo>` and contribute only to the repository's shared audience. Non-public audiences require [server authentication](configuration.md#authentication).
- Override access in the repository settings. For example, set `memory = { read_domains = [] }` to disable memory for that repository.

## Settings

Use [config.toml](configuration.md) to control memory for the service or individual task kinds.

- `memory.enabled = false` disables all memory use.
- `memory.consolidate = false` lets agents read existing memory and stops background updates.
- `memory.max_results_per_search` controls the default and maximum result count, from 1 to 100.

Set `memory.language` to choose the language for new accounts and knowledge. It defaults to `en`. Original names, URLs, paths and identifiers stay intact. Task kinds provide stable roles across model changes. For example, a Codenip router can read project facts and lessons addressed to its own role while its individual rule workers run without memory.

```toml
[memory]
language = "zh-CN"

[memory.agents."github_reviewer.codenip"]
read = ["project", "self"]
focus = "counterexample exception 反例 误判 适用条件"
max_tokens = 300
```

The default profile reads project and self with a budget of 800 estimated tokens. The portable estimate allows three UTF-8 bytes per token up to 8 KiB total, counting the wrapper and JSON escaping. Entries that do not fit are skipped whole. Set `max_tokens = 0` to disable automatic injection or `read = []` to disable both injection and tools. Role targeting governs conclusions. Access to underlying evidence is governed by the task's domain permissions.

## Automatic recall

A new native session receives one short summary from complete entries, along with its role and task control instructions. Follow-ups, retries and restarts that resume the same thread skip automatic recall and reuse its original context. A fresh thread, including a backend switch, gets a new selection. Use `memory.search` and `memory.read` for newer evidence when authorized. Task control credentials still rotate on each turn.

During initial selection, the service filters by authorized domains, role, context generation and freshness before computing BM25. The current context comes first, followed by explicitly related contexts and then topic matches. Symbol, topic, subject, path and body weights are 6, 5, 4, 3 and 1. A matching role or focus boosts the score of an eligible match by 50%. Repeated conclusions share a single block with up to three source IDs. Unrelated knowledge never fills spare space.

Plugins may supply `metadata.memory_query` as a string for topic matching instead of the task prompt, and `metadata.memory_related_contexts` as a list of explicitly related context keys. Topic matching excludes generic words and terms from the current context key to avoid treating shared repository identifiers as relevant topics. These hints affect selection only and cannot widen `read_domains`.

The GitHub reviewer uses the PR branch and trigger bodies. For code reviews it also uses changed paths and identifiers from the pinned diff. The Codenip coordinator queries only its assignment and scoped changes. The catalog and PR description stay out of that query. Individual rule workers and independent-design children receive no memory.

## Search and read sources

- `memory.describe` shows available memory.
- `memory.search` accepts a `query` and optional `topics` and `limit`. Results include source identity, title, topics, revision and an excerpt of up to 800 characters.
- `memory.read` takes a `source_id` and returns the full account, original URLs and contributing task IDs. The default response counts omitted native trace references. Set `include_trace: true` to retrieve them.

Search for an exact context key or historical task ID to locate an account directly. An empty query lists authorized sources. Use specific terms for other searches. Queries match term prefixes, including snake_case components and Chinese character pairs. Search does not translate queries or infer synonyms.

After applying audience and topic filters, `memory.search` ranks context keys, titles, topics and source bodies with BM25. Both search and automatic recall compute rankings from current records without a separate persistent index.

## Inspect memory

In the [Dashboard](dashboard.md), **Memory → Knowledge** searches across subjects, conclusions, PR contexts, topics, symbols, paths and IDs. Filter by domain and role, then open a supporting source to inspect the full account and its task and native evidence references.

**Sources** includes published accounts without knowledge. **Inspect task memory** limits browsing to that task's access. **Injections** preserves the exact text, selected revisions, reasons and byte count at the time of injection. Resumed turns have no new receipt. Older per-turn records remain available.

**Memory → Reviewers** shows the review checks learned for each GitHub login and repository. Search by reviewer, symbol, path or PR. Each check lists its applicable conditions, original comments and distinct PR count. Open **Recent injections** to inspect up to 20 turns that received it. The recorded prompt shows the exact historical version, even if the check has since changed.

## Background jobs

Extraction, consolidation and reviewer profiles use the normal task queue and [backend routing](configuration.md#task-routing). Set `tasks.kinds.memory_extraction`, `tasks.kinds.memory_consolidation` and `tasks.kinds.memory_reviewer` independently. Omitted kinds inherit task defaults. The [example configuration](../examples/config.toml) gives these jobs a separate backend with model credentials.

Every 60 seconds the service checks completed root tasks with a contribution audience. It starts processing when a context has been idle for 5 minutes with no queued, running or waiting tasks. Adjust these intervals with `memory.sweep_interval_seconds` and `memory.idle_after_seconds`.

Completed task records and extraction receipts preserve pending work across restarts. An explicit [rebuild](#rebuild-memory) bypasses the idle window.

### Extraction

`memory_extraction` maintains one detailed Markdown account per audience, context, and context generation. It combines consecutive small contributions into bounded evidence batches, preserving each task's scope and chronology, and updates the existing account with useful new knowledge. Large contributions retain stable chunks for interrupted-work recovery. Extraction receipts advance only with a committed batch and prevent repeated processing. Task and native evidence references accumulate with the account, while original history remains available through tasks and transcripts.

The extraction schema and storage enforce `memory.source_body_max_chars`, which defaults to 16,000 characters. The extraction prompt uses `memory.source_body_target_chars`, which defaults to 75% of the hard limit (12,000 characters with the default limit). Set either in `config.toml`.

Accounts prioritize substantive human feedback, corrected assumptions, concrete methods, design rationale and verified failure modes. They preserve reasons, conditions, sources and the scope and attribution of human feedback. Failed or unfinished work can inform later decisions. Routine requests, approvals, completion status, hashes and dashboard updates alone can leave an account empty.

### Consolidation

`memory_consolidation` turns each complete account into independently searchable knowledge. A point contains one subject, its conclusion and conditions, bilingual topics, symbols, paths and a target audience. The service assigns IDs and source references. It atomically publishes up to 16 points per source revision. The domain manifest in `memory/<domain hash>/manifest.json` selects immutable Markdown accounts and JSON knowledge objects. A change to the account title, body or topics immediately excludes the old knowledge from recall. Advancing processing receipts alone preserves the knowledge. Withdrawing a source clears its points.

### Reviewer profiles

The memory plugin indexes observed review participation from incoming GitHub review events, including unsolicited reviews after the agent has finished. `memory.participants` takes a repository and a technical question or path and returns matching accounts with the original contribution, date and link. Reviews count regardless of who requested them. An approval without comment establishes participation only. Use a fresh extraction to backfill retained PR history.

The background task `memory_reviewer` uses `memory.language` and its own execution policy. It reads attributed review bodies and inline comments from the domain’s participation index. Self-reviews, recognized automation and empty approvals do not establish a preference. The model cites numbered observations. The service resolves those numbers to original URLs, counts each PR once, and stores up to 12 checks per reviewer in the domain’s `reviewers/` directory.

Each batch updates only the checks it names. An empty update preserves all checks. Revisions reuse the existing subject, and each change must cite new feedback. When all 12 slots are occupied, an addition requires an explicit retirement to make room. Editing or removing indexed evidence invalidates the affected profile until it is rebuilt.

## Rebuild memory

To retry failed maintenance, specify the completed source task.

```bash
uv run nyanpasu memory-rebuild SOURCE_TASK_ID
```

The command waits for publication, reuses a completed extraction checkpoint when available, and exits unsuccessfully on failure. Maintenance status, errors, and native history remain visible as ordinary Dashboard tasks.

Upgrades combine existing task accounts for the same audience, context, and generation in order, preserving their contents and keeping old source IDs readable as references to the combined account. Migrated accounts and accounts that exceed a newly lowered limit are compacted on their next extraction update. Background consolidation refreshes stale summaries when source revisions change. To refresh all summaries immediately, run the following command.

```bash
uv run nyanpasu memory-rebuild --all
```

This rebuilds summaries from existing accounts without re-reading native history. Add `--fresh` to apply new extraction policies to the original evidence.

```bash
uv run nyanpasu memory-rebuild SOURCE_TASK_ID --fresh
uv run nyanpasu memory-rebuild --all --fresh
```

Fresh rebuilding replays completed root contributions in the same audience, context, and generation through the selected source task. `--all --fresh` selects the latest completed source in each idle context with native turns, including contexts that have no existing memory. It does not reconstruct legacy accounts without original task evidence.

Each rebuild stages its account and knowledge separately under `memory-rebuilds/`. A single manifest commit publishes both after they succeed. Concurrent changes reject publication. A failed rebuild preserves the previous account and knowledge. Unfinished jobs can recover their staged checkpoints after a service restart.

## Plugin policies

Plugins can provide `memory_policies`, a mapping from task kind to `MemoryPolicy(extraction=..., summary=..., audiences=...)`, or a callable returning that mapping from validated plugin configuration and the runtime configuration. The reviewer includes its configured Agent GitHub login to distinguish automation using ordinary `User` accounts from human feedback.

The runtime registers enabled plugins' policies before recovery. The rebuild CLI registers the same policies without starting pollers or external integrations. Selection uses both the source plugin ID and task kind. Unregistered types use the default policy. Batches split at policy boundaries, and a job rejects recovery if its policy changed. Policy changes require `--fresh` to replace completed historical extraction receipts.

Common extraction rules discard recurring instructions, tool guides, workflow, and routine status, distinguish human opinions from verified facts and agent claims, and prohibit treating recalled memory as new evidence. An optional async `MemoryPolicy.evidence_provider(task, cutoff)` collects plugin-owned source evidence once at the latest contribution in a batch. The provider cannot change memory audiences.

The reviewer fetches original review/inline/comment bodies, excludes its configured Agent account and GitHub Bot accounts, and omits feedback created or edited after source completion. This recovers advice that an earlier agent never fetched in full. If the API fails, existing memory stays intact.

The reviewer retains attributed human feedback and each PR's core behavior, design rationale, constraints and technical retrieval terms. Review summaries lead with the technical change. Follow-ups without new information preserve that substance. The PR maker retains requirements, implemented behavior and design decisions, skipping routine Git and publication steps. Frozen subtask results appear as agent reports in the parent account.
