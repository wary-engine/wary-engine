---
name: wary-util-add-ide
description: Add support for a new IDE, AI coding client, or transcript source to Wary Engine across byte-pinned source admission, live prompt hook adapters, CLI dispatch, skill installation, and verification.
---

# Support a New IDE or Client (`wary-util-add-ide`)

Add a new AI coding client or transcript format to Wary Engine while preserving SHA-256 byte-pinned admission, native source identity, fail-open hook safety, and privacy-safe receipts.

## 0. Pick Only the Seams This Client Supports

Keep transcript ingestion (Part A) cleanly separated from live turn-time hooks (Part B) and client setup (Part C), matching [Architecture](../../../docs/ARCHITECTURE.md). Implement only the parts that apply:

- **Transcript ingestion only (Part A):** Client saves local conversation logs but has no turn-time hook API.
- **Live hook only (Part B):** Client exposes a prompt hook (and optionally MCP) over an existing or non-persisted format.
- **Full client integration (Parts A + B + C):** Client supports both native transcript logs and a turn-time lifecycle hook.
- **Browser web-chat UI:** Do not add a new `wary admit --kind` adapter for a web chat site. Add an exporter under `tools/chat-export/` (`extension/exporters/<site>.js`, `cli.py`, `validate.py`) that emits the shared flat JSON schema already accepted by `wary admit --kind chat-export` (`wary/intake/chat_export_sources.py`).

## Part A: Byte-Pinned Transcript Source Adapter

### Non-Negotiable Invariants

1. **No automatic discovery:** Never scan user home directories or implicitly admit files. Every source enters through explicit `wary admit --kind <slug> --path <file> --approve`.
2. **Real native metadata only:** Anchor `ref` and `native_session_id` on the client's real session or conversation ID, never an ancestor folder UUID or process-assigned numbering. Parse timestamps via `_parse_native_time()` (timezone-aware ISO or finite epoch seconds); never invent missing timestamps.
3. **Exact byte pinning:** Read admitted files exclusively through `_read_admitted_bytes()` so any unapproved byte change fails closed with a hash mismatch.
4. **Reject automated workers:** Detect and reject subagent, headless extractor, or system-only logs so automated traffic is never admitted as human dialogue.
5. **Audit every human-input surface, not just the chat box:** Scan real native client logs before stripping wrapper tags. Preserve human text placed outside the primary request tag (inline artifact or response review comments), quoted referents carried in companion metadata (`@[Quote]` / reply quotes), mid-turn queued prompts, and interactive picker answers. Drop only verified harness boilerplate (`<SKILL>`, `[Slash Command]`, `<environment_context>`, `AGENTS.md` injections), and share one user-text extractor across ingestion, hooks, and any secondary session scanners so parsers cannot drift.

### Files to Wire

1. **`wary/intake/admit.py`:**
   - Add `<slug>` to `KIND_CHOICES`.
   - Allow `--conversation-id` only if one export file can bundle multiple conversations.
2. **`wary/intake/personal_sources.py`** (plus an optional dedicated parser `wary/intake/<client>.py` registered in `_SIBLING_MAP`):
   - Add `'<slug>': '<Display Kind>'` to `KIND_BY_CLI` (`KINDS` derives from it).
   - Implement `default_ref()` using the client's native session ID (and confirm a UUID in a copied parent directory cannot override the native ID).
   - Implement `_session()` to validate the `ref` prefix, verify native session ID consistency, and reject subagent/worker logs.
   - Implement `_dialogue()` returning normalized message dicts (`id`, `role` in `'user'|'assistant'`, `text`, timezone-aware `at`, `time_basis`, and `evidence_regions` using `evidence_spans.attachment_regions()` for attachments or placeholders). Strip client-injected XML/tool envelopes without altering user words.
   - Update `_title()`, `_clean()`, and `native_key()` if this format shares a conversation identity family with another export format.

## Part B: Live Turn-Time Prompt Hook Adapter

### Non-Negotiable Invariants

1. **Fail open always:** Exit `0` on every error, malformed stdin payload, or unreachable MCP server, within the client's hook timeout. Never block the user's prompt and never emit Python tracebacks.
2. **Protocol JSON alone on stdout:** Write only the client's documented hook response schema to stdout. Never print debug logs or banner lines to stdout.
3. **Reuse shared retrieval, switch, and receipt contracts:** Never fork `context_assembly.py` or reimplement settings/dedup logic. Honor `data/state/memory/settings.json` (`enabled`, `all`, `sessions`, `arm`, `exclude`) and privacy defaults (`diagnostics.full` / `diagnostics.receipt_context`).
4. **Deduplicate tool-loop re-entry:** If the client fires its hook before every model call inside a tool loop (like Antigravity `PreInvocation`), scan backwards from the transcript tail so memory retrieval runs once per user prompt and skips mid-turn tool continuations and subagents (see `wary/hooks/antigravity_memory.py:inspect_antigravity_transcript`).

### Files to Wire

1. **`wary/hooks/<client>_memory.py`:**
   - Delegate retrieval, retention, and switch handling to `wary.hooks.wary_prompt.hook_main(reporter=..., event=...)`.
   - Reuse `wary.hooks.codex_memory` helpers (`receipt_payload`, `delivery_envelope`, `should_surface`, `selection_status`) for consistent Markdown receipts and `<wary-delivery>` envelopes.
   - Translate only the client's stdin event JSON and stdout response envelope (including any host-specific protobuf/schema constraints).
   - Handle comment-only turns where the hook stdin `prompt` / `lastUserInput` arrives blank while the comments sit in the latest transcript step: recover only when the final transcript entry is a fresh explicit user step so mid-turn continuations still stay silent.
   - Expose `cli(argv=None) -> int` supporting `-h` / `--help`.
2. **`wary/hooks/wary_prompt.py`:**
   - If the client supplies `transcript_path`, teach `conversation_text()`, `previous_prompt()`, and `compacted_at()` how to extract user/assistant dialogue and compaction boundaries while reading at most `CONVERSATION_TAIL` / `SCAN` bytes from the end of the file.
3. **`wary/cli.py`:**
   - Dispatch `wary hook <client>` in `_dispatch_hook()` and document it in `_format_help()`.

## Part C: Client MCP, Onboarding, and Documentation

1. **`docs/INSTALL.md` and `docs/INSTALL-AGENT.md`:** Document the client's read-only MCP registration (`http://127.0.0.1:18090/mcp/` or `stdio`), hook config snippet, and adapter `--kind <slug>` format.
2. **`skills/wary-util-onboard/SKILL.md`:** Add the client's global skill directory to Step 2 if it uses a distinct path, and add `<slug>` to the supported `--kind` list in Step 5.
3. **Never edit a user's live client settings files without explicit confirmation.**

## Verification

Run only the checks that match the parts you added:

- **Part A (Source Adapter):**
  1. `wary admit --kind <slug> --path <sample>` (no `--approve`): confirms metadata-only preview, manifest unchanged, zero source text printed.
  2. `wary admit --kind <slug> --path <sample> --approve` then `wary preflight --profile api`: confirms clean admission and screening.
  3. Mutate 1 byte of a temporary copy and rerun `wary preflight`: confirms `source_parse` failure with `hash mismatch` and unchanged manifest.
  4. Confirm worker/subagent transcripts and missing-timestamp records fail closed, and an ancestor directory UUID cannot hijack native session identity.
  5. Run a real-archive sweep over actual native client sessions (not synthetic happy-path samples alone) and verify zero unexpected `0`-char user turns: inspect every dropped or empty user entry to confirm it is pure harness boilerplate rather than inline comments, quotes, or attachments.
- **Part B (Live Hook):**
  1. `wary hook <client> --help` exits `0`.
  2. Pipe a sample hook JSON payload with an unreachable loopback `WARY_MCP_URL` (e.g. `http://127.0.0.1:19999/mcp/`) and isolated `WARY_STATE_ROOT`: confirms exit `0`, valid client JSON, fail-open within 3s, and one turn receipt written under `WARY_STATE_ROOT/data/state/memory/turns/<session>/`.
  3. Verify mid-turn continuation / duplicate-prompt skip behavior and privacy-default receipts (`diagnostics.full: false` omits prompt/context text).
- **Tests:** Add focused format/protocol tests in `tests/` (structural parser and hook-contract probes; never claim semantic recall from synthetic dialogue).

## Common Failure Modes to Avoid

- **Duplicate hook execution inside tool loops:** Forgetting to distinguish a fresh user turn from a mid-turn tool continuation when the client fires per model step.
- **Invented timestamps or IDs:** Filling missing timestamps with `datetime.now()` or deriving session identity from a parent directory path instead of native log metadata.
- **Stdout contamination:** Printing warnings or logging to stdout in a hook script, corrupting the client's JSON parser.
- **Blocking on offline MCP:** Letting a timeout or connection error raise an unhandled traceback or emit a non-zero exit code that blocks the user's prompt.
- **Wrapper-tag tunnel vision (`0`-char turns and orphaned quotes):** Extracting only the primary request tag (e.g., `<USER_REQUEST>`) and silently discarding pre-tag inline comments or companion-metadata quote referents, or maintaining separate regex parsers across ingestion, hooks, and secondary session scanners.
