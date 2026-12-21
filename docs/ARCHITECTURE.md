# Wary Engine Architecture

**V1: verifiable memory across AI tools.** This document describes the implementation shipped in this repository.

Wary's central problem is not finding a conversation that mentions a topic. It is preserving what was actually said, who said it, what was adopted or contested, how a later correction changed the earlier position, and which of that history should matter to the next turn.

Three boundaries shape the system:

1. **A model may interpret evidence; it cannot invent its source text.** Extraction points to numbered spans. Deterministic code copies and validates those spans against an admitted transcript.
2. **A memory can be relevant without being authoritative.** Proposals, decisions, interpretations, corrections, and historical claims retain different kinds and stances. The reader should expose the distinction; it does not grant a retrieved statement the right to direct an agent.
3. **An automated process can prepare a change without silently approving it for the owner.** Admission, review, identity, structural folds, and publication have identifiable stages and receipts. Automated acceptance is not identical to human endorsement.

## The path from source to a new session

```text
Human-approved source bytes
  -> source admission + SHA-256 receipt + screening
  -> prepared messages and stage-specific extraction
  -> source-span verification + typed records + review/holds
  -> stable logical identity + Neo4j/Graphiti projection
  -> currency and optional reversible organization
  -> group-scoped, read-only retrieval
  -> bounded hook context or deliberate graph traversal
  -> model interpretation grounded in the retrieved evidence
```

Wary stores the evidence and its evolving representation; the receiving model uses that context to answer. Validate the complete loop in a fresh session: ask a question that needs an earlier decision or correction, then compare the reply and its cited source.

## What each layer is allowed to do

| Layer | Work | Boundary worth preserving |
| --- | --- | --- |
| Admission | Accept a selected source and bind it to its exact bytes and native identity | One-file approval covers those bytes; an explicitly approved recurring policy authorizes future versions within its named folders |
| Scrubbing / preparation | Screen sensitive patterns, normalize dialogue, stage bounded model inputs | A passing screen does not authorize disclosure to an external model |
| Extraction | Suggest typed facts, relationships, standings, and source coordinates | Model-generated wording does not substitute for quoted source |
| Verification / review | Resolve exact spans, validate records, expose failures and holds | A mechanically valid quote is not automatically an owner-approved interpretation |
| Identity / projection | Resolve stable claim identity, write validated graph records | Ambiguous identity candidates are not silently merged |
| Currency / reconciliation | Represent explicit changes and candidate structural folds | History remains inspectable; staging does not equal applying |
| Read / hook | Retrieve group-scoped evidence and prepare bounded context | Relevance is not authority; silence is valid when the turn does not need history |
| Human operator | Authorize sources, targets, cost, review and consequential actions | The agent should not infer consent from access to the repository |

## V1 implementation map

### 1. Admission, source adapters, and screening

- `wary/intake/admit.py` and `wary/intake/personal_sources.py` implement the admission gate and `data/state/personal-sources.json` manifest. The supported input kinds include Codex, Claude Code, Antigravity, Gemini CLI, normalized browser-chat JSON, and official ChatGPT and Claude exports.
- `wary/intake/recurring.py` and `wary/intake/recurring_sources.py` implement `wary schedule`: a standing owner-approved policy for source folders, optional browser exports, inference route, graph target and a daily ingestion allowance. Normal-window and private-window browser accounts have separate selections, output folders and account-bound checkpoints. Each run discovers native sessions, freezes and screens source versions, records their exact-byte admissions and invokes the ordinary incremental ingestion pipeline. A run resumes its frozen inventory before discovering later changes. All recurring inventories on a local calendar date share that date's allowance; a pending run can continue on a later date without discarding its artifacts, spending history or uncertain reservations. This does not broaden the authority of a manual one-file admission.
- `wary/intake/personal_sources.py`, `wary/intake/claude_code.py`, and `wary/intake/chat_export_sources.py` parse native content (plain Codex JSONL, Claude Code JSONL, Antigravity, Gemini CLI, and official ChatGPT/Claude exports). For browser-chat exports, see [the exporter guide](../tools/chat-export/README.md).
- `wary/intake/scrub.py` checks configured engagement-code and other pattern rules before source content is sent into extraction. When configured, rules can live in `data/screen.txt`; also see `WARY_SCRUB_PATTERNS`. Screening is not a universal sensitive-data detector.
- `wary/intake/case_studies.py` accepts structured `interaction-observation-v1` inputs and verifies available quotations against native dialogue before review. The [case-study skill](../skills/wary-case-study-flag/SKILL.md) describes observation capture.

### 2. Preparation, complexity tiering, and incremental selection

- `wary/extract/prepare.py` writes stage-neutral dialogue under a run's `messages/` directory.
- `wary/extract/source_complexity.py` deterministically classifies sources (`light` / `standard` / `heavy`) from length, window count, and code density with zero model calls so operators can inspect work size or route lanes cleanly.
- `wary/extract/increment.py` checks approved source revisions to skip unchanged work when possible, while edits and explicit whole-source runs can require extraction again.
- `wary/extract/model_receipts.py` persists append-only local JSONL receipts (pre-send intent, exact SHA-256 request/response digests, `served_model` provenance with local `model_mismatch` detection, usage, and cost) with zero external tracking dependency.
- Run folders, local model receipts, and inference ledgers are operational evidence. They can include sensitive model inputs, outputs, and source references and must be protected like the sources themselves.

### 3. Extraction, verbatim evidence, and holds

- `wary/extract/evidence_spans.py` numbers messages and sentences (`[12.1]`, `[12.1-3]`). The model returns references; code verifies bounds and copies the precise source substring. Invalid references raise `SpanRefused` rather than producing a plausible retyped quote.
- `wary/extract/contract_extract.py`, `wary/extract/principles_extract.py`, `wary/extract/layer_standing.py`, `wary/extract/layer_open.py`, `wary/extract/combine_layers.py`, and `wary/extract/links.py` produce candidate records and saved-link `REFERENCE` / `ArticlePassage` entries over shared layer prompts and deterministic verification seams (with configurable `links.enabled` and `links.fetch` defaults in `wary.yaml`, supporting fully offline mode when `links.fetch: false`).
- `wary/extract/gpu.py` provides bulkhead resource-pool and priority admission control (`none`, `exclusive`, `lanes`, or `gateway` per configured endpoint) so single-GPU hosts serialize safely, multi-GPU hosts avoid artificial cross-card contention, and interactive hook judgments apply configurable load shedding (`hook.contention.on_busy`).
- `wary/intake/holds.py` separates operational pause gates (`data/state/holds.json`) and recurring execution windows (`schedule.<scope>.window`) from hardware compute locks.
- `wary/graph/records.py` and `wary/extract/entity_binding.py` validate types and identity relationships; `wary/graph/review_queue.py` makes refused and held items visible.

An accurate quotation proves *that the words appeared in the admitted source*. It does not prove the interpretation of those words, their continued applicability, or their adoption by the user. [Record kinds and stances](RECORD-CONTRACT.md) preserve these distinctions.

### 4. Stable identity and graph publication

- `wary/graph/identity.py` maintains stable `wary_logical_id` values across re-extraction under `data/state/record-identity/`.
- Unresolved same-message identity candidates remain pending until `wary/graph/judge_identity.py` / `wary/graph/resolve_pending.py` records `same`, `supersedes`, `different`, or `unsure`.
- `wary/graph/records.py`, `wary/graph/projector.py`, `wary/graph/projection_target.py`, and `wary/graph/graph_write.py` project validated `EpisodicNode`, `EntityNode`, `EntityEdge`, and `EpisodicEdge` data to Neo4j using deterministic UUIDs, `dev_group` protection, and per-group Neo4j target pinning (`neo4j-target.json`) so incremental checkpoints cannot silently drift across databases.

The graph preserves source-linked assertions and relationships. It is not itself a truth oracle. A model's inference, a tentative concern, and an adopted decision must remain distinguishable to a reader.

### 5. Temporal currency and local maintenance

- `wary/graph/currency.py` stages and reviews candidate `replaces`, `suspends`, and `refines` relationships. A later statement does not automatically erase an earlier one. A refinement needs to preserve both what **changed** and what **remains**.
- `wary/librarian/reconcile_pipeline.py` runs deterministic clustering (Tier 1), bounded model investigation using `wary/librarian/live_librarian.py` over plain OpenAI Chat Completions tool calling (supporting local models with `wary/extract/gpu.py` admission as well as cloud/BYOM providers under optional `--max-dollars` caps, Tier 2), then stages `wary-concept-correspondence-1` proposals (Tier 3). Staging does not mutate Neo4j.
- `wary/graph/fold.py` and `wary/graph/repair_common.py` support reversible structural folds and pre/post checks. Backup verification is required by default, and the plan digest requires confirmation. An operator can explicitly select `--skip-backup-verification`; the receipt records that choice.

V1 reconciliation uses a bounded tool-calling loop with the configured local or hosted provider.

### 6. Read path, inspection, and prompt hooks

- `wary/recall/serve.py` provides a read-only MCP server over `graphiti_core`, restricts tools through an allowlist, and exposes graph inspection and retrieval functions from `wary/graph/audit.py`, `wary/recall/canonical_search.py`, `wary/recall/node_reads.py`, `wary/recall/graph_traversal.py`, `wary/recall/prepared_view.py`, and `wary/extract/links.py` (with one-way read-only OKF/Markdown inspection bundles in `wary/recall/okf_export.py` via `wary export`). It defaults to `--tool-profile core` (`12` typed read tools including `search_passages` when `links.enabled` is true, and `resolve_nodes(mode="hybrid", center_node_uuid=...)`, keeping Turn-1 MCP schema footprint compact); `--tool-profile full` (or `server.tool_profile: full` / `WARY_MCP_TOOL_PROFILE=full`) also exposes `traverse_graph` (bounded neighborhood, bridges, claim chains, and conversation digest) plus the 5 legacy Graphiti read tools (`search_nodes`, `search_memory_facts`, `get_entity_edge`, `get_episodes`, `get_episode_entities`, `18` total).
- `wary/hooks/wary_prompt.py`, `wary/hooks/codex_memory.py`, and `wary/hooks/antigravity_memory.py` deliver bounded, turn-deduplicated context assembled by `wary/recall/context_assembly.py` and its modular stages (`wary/recall/hook_queries.py`, `wary/recall/hook_retrieve.py`, `wary/recall/hook_select.py`, `wary/recall/hook_render.py`). Paid recall shares optional pre-dispatch dollar and call limits with the reader via a common ledger ([shared budgets](OPERATOR.md#share-an-api-budget-with-the-reader)).
- Ordinary hook retrieval returns as soon as the search finishes, with a 30-second retrieval deadline. The judged hook has a separate 90-second deadline. The client command hook has a 120-second safety timeout.
- A recall question that identifies a subject, as in the fictional questions “For Lantern, what did we choose?” and “Which label did we choose for Lantern?”, requires evidence tied to that name. The reader checks a resolved project name or alias, the record’s own project annotation, or an exact source passage. A verified preceding question can identify the subject of a short answer. The hook also checks source windows and supplemental results before delivery.
- The [traversal skill](../skills/wary-traverse/SKILL.md) guides deeper reconstruction when a compact ambient hook is insufficient.

A hook receipt demonstrates what context was prepared. A native chat check demonstrates whether the client delivered it and the model used it. These are different observations; keep both in evaluation.

## Operational boundaries

**Source boundary.** Approving a transcript's exact bytes or a recurring source policy is not equivalent to approving every claim an extractor will derive from it. A recurring policy covers only its named source folders, browser sites, inference route, graph target and limits. Do not send material to an external inference route before confirming both the actual destination and authorization to send it.

**Graph boundary.** Configure matching Neo4j database and group across writers, readers, and hooks. Group-pinned reads are application scoping; they do not replace Neo4j account permissions or OS isolation. A service bound to loopback is still reachable by other local processes.

**Model boundary.** The system can validate evidence spans and typed contracts, but relevance ranking and interpretation remain fallible. Its evaluations should include *quiet controls*, corrected decisions, contested history, and wrong-but-plausible retrieval.

**Change boundary.** Durable-group authorization, staged currency review, fold approval, backups, source withdrawal, and recovery are distinct operations. The operator guide describes the gates and retained-copy consequences.

**Secrets and diagnostics.** Keep credentials in private environment configuration. Protect run directories, casebooks, source exports and hook receipts like the original conversations; use the operator guide's source-footprint workflow to trace retained local files.

## Read next

- [Installation entry point](INSTALL.md) — human and agent paths
- [Operator guide](OPERATOR.md) — source refresh, corrections, recovery, withdrawal
- [Record contract](RECORD-CONTRACT.md) — exact kinds, stances, and span verification
- [Export tools](../tools/chat-export/README.md) — browser-chat capture and limitations
- [Versions and prereleases](VERSIONING.md) — release labels and compatibility
