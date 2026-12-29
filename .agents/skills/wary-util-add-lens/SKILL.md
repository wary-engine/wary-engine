---
name: wary-util-add-lens
description: Add a clean-room extraction lens to Wary Engine across LensSpec registration, span and floor verification, batch wiring, record/identity contracts, wording review gates, and real-conversation evaluation.
---

# Add an Extraction Lens (`wary-util-add-lens`)

Extend Wary Engine's declarative clean-room lens engine (`wary/extract/lenses.py`) without breaking deterministic span verification, owner-floor attribution, logical identity isolation, or opt-in V1 defaults.

## 0. Scope Gate Before Writing Code

1. Check existing core layers (`governing`, `principles`, `standing`, `open`) and clean-room lenses (`deliverable`, `world`, `project`, `state`, `resonance`) first. Do not create a new lens if an existing lens already captures the signal.
2. Keep every new lens **strictly opt-in**: `extract.lenses` in `config/wary.yaml` defaults to `[]` so V1 Core stays lean unless the operator opts in via `config/wary.yaml` or `WARY_LENSES`.
3. Decide up front whether the lens reuses existing `LENS_KINDS` and `SUBJECT_TYPES` in `wary/graph/records.py` or requires a new record kind (which adds Seam 3 below).

## 1. Seam 1: `LensSpec` and Deterministic Materializer (`wary/extract/lenses.py`)

Author three small functions and register one `LensSpec` entry in `LENS_SPECS`:

1. **Prompt and strict JSON schema (`_<name>_prompt()`, `_<name>_schema()`):**
   - Never ask the model to retype verbatim quotes. Every evidence field must take numbered span selectors (single `12.1`, range `12.1-3`, or comma-separated `75.2,79.1`) matching `wary/extract/evidence_spans.py`.
   - Keep instructions narrow and semantic: prefer closed enums, explicit exclusion criteria, and near-miss sinks over prose boilerplate.
2. **Deterministic materializer (`_materialize_<name>(item, messages, index)`):**
   - Materialize every cited span through `materialize_multi_span(selector, messages, owner_only=spec.owner_only)` so `evidence_spans.materialize` verifies bounds and copies exact bytes from the admitted transcript.
   - Let malformed, out-of-bounds, or off-floor spans raise `evidence_spans.SpanRefused` or `ValueError` so `materialize_lens_output()` routes them into `refused` and `review_queue.from_refused()` instead of silently dropping or repairing them.
   - Emit complete `wary-record` dicts (`key`, `kind`, `statement`, `subject`, `subject_type`, `actor_role`, `actor_name`, `stance`, `adoption`, `changes`, `conditions`, `reason`, `uncertainty`, `evidence`, `lens`, `review: 'code-checked, not reviewed'`).
3. **Register `LensSpec` in `LENS_SPECS`:**
   - Choose a unique `prefix` that does **not** collide with existing prefixes (`K`, `P`, `S`, `O`, `D`, `W`, `PJ`, `ST`, `RS`).
   - Set `owner_only=True` if claims belong strictly to the owner's floor (`build_live_packet()` and `stage_lens()` then default to compact-assistant whole-chat rendering via `floor_spans.render_gated()`).
   - Set `wording_reviewed=False` until the owner explicitly reviews and approves the prompt and schema.
   - Wire optional `build_critic_prompt` / `build_critic_schema` and `has_critic=True` only if an Extract -> Verify split is needed.
4. **Deduplication, packet context, and batch sizing:**
   - Check `_dedupe_lens_records()` if window overlap needs custom deduplication keys for your new lens.
   - Check `build_live_packet()` if the lens requires extra pre-injected context (similar to `known_projects` for `project`).
   - Check `stage_lens()` token budgets (`LOCAL_LENS_MAX_TOKENS` / `CLOUD_LENS_MAX_TOKENS`) and `merge_into_combined()`.

## 2. Seam 2: Live-Ingest, Batch Wiring, and Configuration

1. **`wary/extract/live_ingest.py`:** Add the new lens name to `SUPPORTED_LENSES` (validated separately from `LENS_SPECS` in `_parse_lenses()`). `commit()` already dispatches registered clean-room lenses via `shared_lenses.LENS_SPECS` and `materialize_lens_output()`; only add custom post-materialization metadata if your lens emits extra summary artifacts like `project_segments`.
2. **`wary/extract/ingest.py`:** `_clean_lenses_for()` reads `LENS_SPECS` and `enabled_lenses()`, so batch `wary ingest` picks up registered opt-in lenses automatically. Check `ingest.py` only if the lens needs a pre-stage graph query before calling `lenses.stage_lens()`.
3. **`config/wary.yaml.example`:** Document any new optional `llm.roles.<lens>` override or `extract.lenses` note if operators are expected to configure it.

## 3. Seam 3: Record Contract and Identity Isolation (Only for New Kinds or Extra Edge Fields)

Skip this seam when reusing existing `LENS_KINDS` and `SUBJECT_TYPES` with no new persisted edge fields:

1. **`wary/graph/records.py`:** Define `<NAME>_KINDS`, include it in `LENS_KINDS` (`LIBRARIAN_KINDS` derives from it), add any new subject type to `SUBJECT_TYPES`, and wire persisted `extra_fields` into projection planning (`plan()`) and claim read-back (`claim()`).
2. **`wary/graph/identity.py`:** Add an explicit isolated branch in `family(kind)` so re-extraction never conflates the new lens's records with `'governing'`, `'principle'`, `'standing'`, or `'open'` claims.
3. **`wary/graph/belief_prereview.py`:** Confirm `allowed` includes the new kind if it participates in prereview or currency.
4. **`docs/RECORD-CONTRACT.md`:** Update only when the public record contract changes (see [Record contract](../../../docs/RECORD-CONTRACT.md)).

## 4. Seam 4: Owner Wording Gate and Real-Conversation Evaluation

1. Never invoke live model extraction on unreviewed wording (`wording_reviewed=False`) without showing the exact prompt and schema for owner review.
2. Evaluate on frozen, real admitted conversations (never synthetic dialogue). Report precision, recall, F1, and span-refusal counts separately before flipping `wording_reviewed=True`.

## 5. Minimum Verification

Run targeted offline checks before any live model run:

1. Unit test `build_live_packet()`, `materialize_lens_output()`, and `records.validate()` on a small structural fixture:
   - valid span selectors materialize exact source bytes and pass `records.validate()`,
   - out-of-bounds or malformed spans land in `refused` (never silently accepted or dropped),
   - off-floor assistant spans are refused when `owner_only=True`.
2. Verify `enabled_lenses()` accepts the lens when opted in via `WARY_LENSES` or `config/wary.yaml` and omits it by default.
3. Run an offline `wary ingest --dry-run` with `WARY_LENSES=<name>` against a locally admitted source to verify packet preparation, route resolution, and schema wiring without calling a model or mutating Neo4j.

## Common Failure Modes to Avoid

- **Key prefix collision:** Reusing `K`, `P`, `S`, `O`, `D`, `W`, `PJ`, `ST`, or `RS`, which breaks combined-artifact keys.
- **Retyped quotes:** Asking the model for raw quote strings instead of numbered span selectors.
- **Identity family fallthrough:** Adding a new record `kind` without a branch in `identity.family(kind)`, causing it to fall through to `'governing'`.
- **Unreviewed live runs or synthetic evals:** Flipping `wording_reviewed=True` without owner inspection or claiming quality from made-up chat logs.
