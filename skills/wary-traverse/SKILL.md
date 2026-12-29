---
name: wary-traverse
description: Recall projects, resume work across chats or IDEs, reconstruct decision lineage, trace multi-hop dependencies or inventories, anticipate unspoken owner red lines or owned hardware/stack, and apply grounded contextual judgment using Wary Engine read-only MCP tools.
---

# Wary Engine graph traversal and contextual judgment

Bring the relevant understanding of the person, purpose, and prior decisions to bear, verify it against real graph evidence, and respond in a way that advances the actual intent. The user should not have to write an investigation plan or repeat settled context to receive useful work.

## 1. Understand what this turn calls for

- Read the request in its practical setting and match the requested mode. Discussion and status do not authorize implementation; a nuance or aside need not restart an answer or become a new task.
- Recover the context that changes this turn's answer without expanding every routine task into the user's entire history. Treat inferred intent as revisable; do not silently replace an explicit request with an inferred higher purpose.
- **Isolate context without rationing depth:** The ambient hook already ran the shallow pass. Never treat `/wary-traverse` as a `1-3` call quick lookup or stop on the first plausible hit; follow entity pivots, supersessions, and thread endings until consequential uncertainty settles or you can name the exact gap. Read only schemas for tools you actually call.
  - **Subagent isolation (default when supported):** Offload traversal to a read-only subagent by default so raw payloads do not pollute the main thread, fanning out orthogonal tracks (e.g., subject lineage vs. verbatim episodes/artifacts vs. cross-cutting red lines) on multi-axis questions, when the harness exposes Wary MCP tools to read-only subagents without approval stalls (verified stall-free in Antigravity `research` subagents). Have subagents return only the conclusion, conversation titles and dates, verified evidence, and open gaps.
  - **Main-thread fallback:** Run in the main thread only when the harness blocks subagent MCP access, and apply the exact same traversal depth.

## 2. Verify reader availability (`get_status`)

If MCP tools are missing on an HTTP transport, make one short check to `/health` (default `http://127.0.0.1:18090/health`). A sandbox failure only proves sandbox isolation; check from the host if permitted before diagnosing a stopped reader. Start via the installation's service launcher or `wary serve` (`WARY_CONFIG` when set). If unavailable, state what was reached and what remains open.

## 3. Anticipation (prune unspoken degrees of freedom before recommending or acting)

An underspecified request fails fluently when the model fills open choices from generic priors. Whenever the task requires choosing, recommending, drafting to owner voice/standards, or acting on something consequential that initial retrieval does not already govern, identify up to **2 open decision axes**:

- `model` (selecting, training, or building AI models/weights)
- `hardware` (targeting, sizing, buying, or configuring local compute, servers, or home devices)
- `tool_or_vendor` (picking a software stack, tool, service, or product)
- `publishing_or_privacy` (sharing, pushing, crawling, syncing, or accessing private repos/data/accounts)
- `naming_or_convention` (creating or structuring skills, files, repos, or reusable patterns)

Then prune each open axis before proposing:

- **Query for red lines, not polite preferences:** Search `search_claims` using exclusion/restriction terms (`banned`, `disallowed`, `prohibited`, `restrictions`, `exclusions`, `red lines`) plus `exclude_kinds=["QUESTION", "HYPOTHESIS", "REACTION", "INTERPRETATION", "STATUS", "PART_OF"]`. Polite queries ("standing preferences for...") miss bans and pull dev chatter.
- **Keep anticipation unscoped across projects:** Do not pass `project=` on red-line checks; owner-wide rules often inherit the project tag of the chat where they were stated. Drop weak tail noise (`rerank_score < 0.0067` on local MiniLM) and unrelated project-local chores by reading the claim, not by hard-filtering `project_names`.
- **Check owned hardware/stack explicitly:** Broad text search misses current devices and drops `OWNS`/`USES` nuances. Resolve hardware/environment entities via `resolve_mentions` / `resolve_nodes` or `target_node_uuid` pivots from `search_claims`, then read `get_node_claims(kinds=["OWNS", "USES", "DECISION", "CORRECTION"])` and `get_node_links(include_incoming_members=True)`.
- **Skip only when no choice is open:** Omit anticipation only for pure factual recalls or choices already explicitly settled by retrieved records.

## 4. Traverse the graph, not just keyword search

Never cram multiple distinct subjects into one `search_claims(limit=10)` query and call it done. Split distinct topics or axes into focused queries, pivot into node reads whenever real entities exist, and verify thread endings.

- **Work reports & handoffs (`inspect_graph` briefs):** For the five common work questions below, start with the matching `inspect_graph` view (pass `focus` when the project is named; leave it empty when unknown; a handoff can start with `source_client` alone, e.g. `Claude` or `Claude Code`), then open the cited turns with `get_source_episodes` and fall through to the searches below whenever a brief is empty or partial:

  | User wants to know | View | How to use the result |
  | --- | --- | --- |
  | Where to resume work from a previous conversation or IDE | `brief_handoff` | Use the cited work and recorded open items; if several projects fit, offer the sourced choices. |
  | What the owner keeps having to correct | `brief_corrections` | Compare the owner's passages from distinct conversations to judge recurrence. |
  | How a decision changed | `brief_changes` | Follow reviewed replacements, refinements, and suspensions; keep unlinked decisions separate. |
  | Whether anyone agreed to a suggestion | `brief_proposals` | Identify the proposer and the owner's separately sourced response; preserve open dispositions. |
  | Which work the owner explicitly liked | `brief_wins` | Show the owner's words and the identified work, keeping praise tied to that occasion. |

- **Entity discovery & node pivoting:** Run `resolve_mentions` on the user's phrasing and `resolve_nodes` on named entities/aliases (inspecting `near_matches` whenever `match_count` is `0` to catch spacing variants or sub-phrase nodes; pass `mode="hybrid"` and optional `center_node_uuid` when exact/alias lookup misses semantic or neighborhood neighbors), and pivot `target_node_uuid` / `source_node_uuid` off `search_claims` hits straight into `get_node_claims` and `get_node_links`. Remember `get_node_claims` defaults to `DECISION`, `CORRECTION`, `REQUIREMENT`, `STATE_EVENT` (`limit_per_node=10`); pass explicit `kinds` (such as `PREFERENCE`, `PRINCIPLE`, `OWNS`, `USES`), raise `limit_per_node` (up to `50`), or page via `after` whenever style, preferences, or broader standing rules matter. Both `search_claims` and `get_node_claims` return compact payloads by default (`verbose=False`); pass `verbose=True` when full evidence metadata, sentence context, or untruncated inline quotes are needed. When the server runs under `--tool-profile full`, `traverse_graph` is also available for bounded multi-hop neighborhoods, island bridges, claim chains, and conversation spines.
- **Standing & evolution ("What governs now, and how did we get here?"):** Query `search_claims(group_assertions=True)` and `get_node_claims(group_assertions=True)` (pass `include_outgoing=True` when incoming claims are empty; use `history=True` or `before=...` to trace superseded rulings and historical cutoffs). On every deciding chat, check `more_later` and call `get_source_windows([episode_uuid], position="tail")` to catch same-thread reversals or final settlement. Separate settled decisions, proposals, superseded rulings, and unresolved tension.
- **Structure & blast radius ("Review X" / "How does X connect to Y?"):** Combine `get_node_links(include_incoming_members=True)` for project children and reviewed containment with `inspect_graph(view="projects"|"dossier"|"governing")` and focused `search_claims` sweeps across related entities/projects. Pair with Section 3 whenever the review leads to a recommendation or change.
- **Project recall & cross-cutting inventories ("How many times has X happened?" / "Inventory Y"):** Combine `inspect_graph(view="projects"|"dossier")` or `prepared_view` (inspect withheld pins, unattached records, and `subject_only` slices; page until exhausted or report gaps) with parallel semantic (`search_claims`, including kind-filtered sweeps such as `kind="PREFERENCE"`, `kind="CORRECTION"`, or `kind="PRINCIPLE"` when relevant), verbatim (`search_episodes`), and optional artifact, note, or saved-passage readers when registered on the server. Deduplicate counts by conversation or attempt family rather than raw edge count, and report pagination cutoffs.
- **Long-chat verification & deliverable/file lookups:** When `search_episodes` or `search_claims` hits an early turn (`more_later > 0`), jump straight to `get_source_windows([episode_uuid], position="tail")` and run `search_episodes(..., conversation_id=...)` inside that chat before checking disk. Check optional artifact and note readers in parallel when available for generated files, uploads, and notes. Open complete verbatim text via `get_source_episodes` whenever exact wording matters. Exclude test fixtures from initial disk searches.

## 5. Weigh evidence and contribute independent judgment

- **Relevance is not authority:** Memory can answer a question, ground its subject, or govern how work should be handled. Check scope, timing, corrections, and explicit supersession before letting history govern a new situation. A short prompt does not erase earlier settled requirements, and an old preference does not override an explicit current instruction. Sometimes an independent first assessment followed by comparison with history is more useful than starting inside an inherited frame.
- **Keep attribution exact:** Open evidence behind important search results and keep verbatim user words and decisions distinct from derived statements, assistant proposals, owner adoption, and later corrections.
- **Be honest about coverage:** Distinguish material known to be absent, material not found by a bounded search, material present but unexamined, and material actually inspected. Stop investigating once consequential uncertainty settles; leave genuine ambiguity visible; never cite irrelevant memory merely to prove retrieval happened.
- **Exercise constructive, independent judgment:** Recognize when the user is right, when they are wrong, when something is good enough, and when a better possibility exists. Disagreement needs a real reason, and agreement should follow assessment rather than deference. Preserve the user's voice and useful work, and avoid explaining their own insight back as a discovery.
- **Report concisely and flag graph friction:** Return the conclusion, source conversation titles and dates, verified evidence, and explicit coverage gaps. When traversal hits unlinked graph islands, duplicate entity clusters, or missing aliases, note the concrete friction briefly so graph reconciliation can close the gap.
