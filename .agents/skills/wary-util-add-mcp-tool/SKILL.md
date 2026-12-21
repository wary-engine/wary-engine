---
name: wary-util-add-mcp-tool
description: Add or modify a read-only Wary Engine MCP tool while preserving group pinning, Turn-1 schema token budgets, dual-consumer hook callers, EntityCatalog acceleration, and release parity contracts.
---

# Add or Modify an MCP Tool (`wary-util-add-mcp-tool`)

Extend Wary Engine's read-only MCP surface (`wary/recall/serve.py`) without widening Turn-1 schema bloat, breaking live hook callers, bypassing `EntityCatalog`, or violating read-only group isolation.

## 0. Design Gate Before Adding a Tool

1. **Read-only invariant:** `wary/recall/serve.py` exposes zero write, delete, or mutation tools. Every tool must be strictly read-only and pinned to one configured `group_id`.
2. **Audit programmatic callers first (`hook_retrieve.py` and typed readers):** `:18090` MCP tools are not only called by external hosts; `wary/recall/hook_retrieve.py` calls them over HTTP on every live turn (`search_claims`, `search_episodes`, `resolve_mentions`, `get_node_claims`, `get_node_links`, `get_source_windows`, `get_source_episodes`). Prefer enriching an existing typed payload already in memory (for example, returning `source_node_uuid` / `target_node_uuid` inline on `records.claim()`) rather than adding a new per-turn round-trip tool.
3. **Protect the Turn-1 schema budget:** Eager MCP hosts inject every registered tool's JSON schema, docstring, and `MCP_INSTRUCTIONS` on Turn 1. Keep the default `core` surface lean and keep tool docstrings to 2 to 4 crisp lines (contract, key parameters, guardrails), never multi-paragraph essays.

## 1. Seam 1: Tool Profile and Optional-Feature Gating (`wary/recall/serve.py`)

Choose the narrowest visibility gate that fits the tool:

- **Default `core` profile:** Register unconditionally inside `restrict()` only for high-value typed reads every agent needs on Turn 1.
- **`full` profile only (`--tool-profile full` / `server.tool_profile: full` / `WARY_MCP_TOOL_PROFILE=full`):** Register typed Wary full-only tools (such as `traverse_graph`) inside `restrict()` under `if profile == 'full':` (with `expected_read` updated to match), and keep raw Graphiti compatibility tools inside `register_read_tools()` and `LEGACY_READ_TOOLS`.
- **Optional extension guard:** Gate optional readers behind explicit feature guards (e.g., `_artifacts_enabled()`, `_notes_enabled()`, `owner.has_optional_extension(...)`) so uninstalled features never register tools or bloat Turn 1.

For every registered tool:

1. Decorate with `@server.mcp.tool(annotations=READ_ONLY_ANNOTATIONS)` (`readOnlyHint=True`, `destructiveHint=False`, `idempotentHint=True`, `openWorldHint=False`).
2. Keep `_build_mcp_instructions()` synchronized with the active `tool_profile` and optional guards, never naming disabled or write tools.
3. Keep `health_payload()` accurate (it automatically reflects `tool_profile`, `tool_count`, `tool_names`, `code_fingerprint`, and `instructions_sha256`).

## 2. Seam 2: Group Pinning, Visibility Filters, Bounds, and Safe Errors

1. **Group pinning:** Resolve the configured group through `_pinned_group(server, ...)` and refuse any cross-group request explicitly. Pass `routing_='r'` on every Neo4j query.
2. **Published predicates and schema prefix:** Filter graph reads through `published_episode`, `published_node`, `published_edge`, and `coalesce(m.wary_committed, true)`. Use `owner.schema_text(...)` or `owner.prop(...)` rather than hardcoding property prefixes.
3. **Strict input bounds and embedding hygiene:** Enforce explicit caps on list sizes, `limit` ranges, `offset >= 0`, string lengths, and `_parse_iso_cutoff()` for `before` / `at` cutoffs. Strip embedding vectors before returning results (follow `_to_node_result` / `_format_fact_result`).
4. **Sanitized errors:** Catch unexpected exceptions and return a concise `{"error": "..."}` dict. Never expose raw Cypher, connection URIs, or source text in error messages.

## 3. Seam 3: Non-Obvious Runtime and Reader Seams

1. **`EntityCatalog` on synchronous wrappers:** Any custom wrapper around `driver.client.execute_query` (see `PreparedViewReader` in `wary/recall/serve.py`) silently bypasses the sub-millisecond `EntityCatalog` unless it sets `_wary_catalog_enabled = node_reads.supports_catalog(driver)` (`wary/recall/node_reads.py`).
2. **Stale-daemon `_FINGERPRINT_FILES` (`wary/recall/serve.py`):** Add always-shipped core recall modules to `_FINGERPRINT_FILES`. Append optional modules dynamically inside `code_fingerprint()` only when `path.is_file()` so scrubbed installs without optional extensions stay clean.
3. **Hook callers and test overrides (`wary/recall/hook_retrieve.py`):** If turn-time retrieval calls the new or changed tool, update `retrieval_branches()` and remember that `_override(...)` checks `wary.recall.context_assembly` before `hook_retrieve`, so unit tests monkeypatching hook helpers must patch `context_assembly` as well when applicable.

## 4. Seam 4: Skill Parity and Documentation Contracts

1. **`skills/wary-traverse/SKILL.md` parity regex:** Release contract tests mechanically extract every backticked `` `(?:get|search|resolve|inspect|prepared)_[a-z_]+` `` identifier from `skills/wary-traverse/SKILL.md` and fail if any referenced tool is absent on the default `core` server. Never backtick a `full`-only or optional-extension tool as a default tool in [wary-traverse](../../../skills/wary-traverse/SKILL.md).
2. **Config and architecture docs:** Update `config/wary.yaml.example` if a config setting changed, and update the tool-profile count and summary in [Architecture](../../../docs/ARCHITECTURE.md). Avoid `&` in Markdown headings linked by other documents so local anchor checks and GitHub heading slugs stay aligned.

## 5. Minimum Verification

Test against an isolated `serve.MCPServer` (without mutating module-level `serve.mcp`) for both `tool_profile='core'` and `tool_profile='full'`:

1. Every registered tool carries `readOnlyHint=True` and `destructiveHint=False`, and zero write/delete tool names appear in `tools` or `mcp.instructions`.
2. `health_payload(isolated)` reports expected `tool_profile`, `tool_count`, `tool_names`, `code_fingerprint`, and `instructions_sha256`.
3. Cross-group requests fail closed, invalid parameter bounds return structured `{"error": ...}` dicts, and `skills/wary-traverse/SKILL.md` backtick parity passes against default `core` tools.
4. Measure the serialized Turn-1 wire size (tool schemas + docstrings + `MCP_INSTRUCTIONS`) on `core` whenever adding or editing a default tool to prevent silent context bloat.
5. Run the shipped offline test suite (`pytest tests/`).

## Common Failure Modes to Avoid

- **Turn-1 schema bloat:** Adding a rarely used tool to `core` or writing a 25-line docstring that every eager MCP client pays for on every conversation.
- **Orphaning `wary-traverse` parity:** Backticking a `full`-only or optional tool in `wary-traverse/SKILL.md` and breaking the default-server parity test.
- **Silent `EntityCatalog` bypass:** Wrapping `driver.client.execute_query` without propagating `_wary_catalog_enabled`.
- **Hardcoding optional modules in `_FINGERPRINT_FILES`:** Causing missing-file churn or broken fingerprints in installs without optional modules.
- **Breaking live hooks when gating a tool:** Moving a tool out of `core` without checking whether `hook_retrieve.py` still calls it directly.
