---
name: wary-capture
description: Capture durable decisions, corrections, principles, and standing context from a live AI session into Wary Engine using fresh read-only subagents and deterministic span verification (`wary ingest-live`), with zero metered extraction API keys.
---

# Wary live capture (`wary-capture`)

Optional immediate-save shortcut: turn a finished work stretch into verified, provenance-pinned Wary Engine memory right away instead of waiting for Wary's automatic nightly scheduled capture (`wary schedule`), with zero metered extraction API keys.

Most users rely on automatic nightly capture (`wary schedule configure` + `wary schedule autostart`) to ingest completed chats continuously. Use `/wary-capture` when you want a specific session committed immediately for your very next chat.

## Core Rules

1. **Never extract inline in the active session.** Always delegate extraction to **parallel fresh read-only subagents** (one per prepared lens packet). Inline self-extraction leaks in-conversation instructions and tone constraints into memory summaries, degrades recall, and inflates context cost.
2. **Never retype verbatim quotes as evidence.** Every prepared packet uses numbered sentence spans (`[12.1]`, `[12.1-3]`). Subagents select span IDs only; `wary ingest-live commit` resolves exact source bytes deterministically and routes any invalid span (`SpanRefused`) to the review queue rather than dropping it silently.
3. **Never silently admit unauthorized transcripts.** Pass `--approve` to `wary ingest-live prepare` only when the user explicitly asked to capture this session or already approved it. Otherwise stop and surface the `admission_required` receipt.
4. **Never write to an unapproved durable group.** Honor `WARY_GROUP_ID` / `WARY_LOCAL_GROUP` and `destinations.json` (`wary setup --authorize-group <group>`). Refused or held records stay visible in the review queue.

## Workflow (4 Steps)

### 1. Prepare focused lens packets (zero LLM calls)

Run `wary ingest-live prepare` against the current or named native session file (or an already-admitted `--ref`):

```sh
wary ingest-live prepare \
  --kind codex|claude-code|antigravity|chat-export|chatgpt-export|claude-export|gemini-cli \
  --path PATH_TO_SESSION_FILE \
  --group TARGET_GROUP \
  --profile local \
  [--approve]
```

*(For a checkout without the installed console script, run `python -m wary.extract.live_ingest prepare ...`. Add `--lenses governing,principles,standing,open` when full open-layer capture is wanted; default is `governing,principles,standing`.)*

Read the JSON manifest printed to stdout:
- If `"status": "admission_required"`, stop and ask the user to approve before rerunning with `--approve`.
- If `"status": "unchanged"`, every message in the session is already committed in Neo4j — stop cleanly with zero subagent calls.
- If `"status": "prepared"`, note `run_dir`, `mode` (`new` or `grown`), `packets`, `scrub` (if `"flagged": true`, the prepared packets and `messages.json` have confidential matches deterministically masked with `[REDACTED_*]` placeholders and no unmasked snapshot was copied to `run_dir`), and `commit_command`.

### 2. Run parallel fresh read-only subagents (one per packet)

For each entry in `manifest.packets` (e.g. `governing`, `principles`, `standing`), launch one **fresh, read-only subagent** in parallel using the active coding harness's native subagent tool (riding the existing seat at $0 extra API cost).

Give each subagent ONLY:
- Its assigned `prompt_path` and `schema_path` (from `manifest.packets[lens]`),
- Hard constraint: read ONLY those two files; do NOT read the active session's scratch files or run commands; return ONLY a single valid JSON object matching `schema.json` using span IDs from `prompt.txt`.

Save each subagent's exact JSON output to `manifest.packets[lens].output_path` (`<run_dir>/outputs/<lens>.json`).

### 3. Deterministically verify, combine, and commit

Run the `commit_command` printed by `prepare`:

```sh
wary ingest-live commit --run RUN_DIR --group TARGET_GROUP --profile local --model SUBAGENT_MODEL_LABEL
```

*(Pass `--no-project` to verify span resolution, validation, and layer combination without touching Neo4j.)*

- If `manifest.scrub.flagged` is `true`, `commit` stops at exit code `2` and emits `status: "scrub_review_required"` with `scrub_review_packet` (`prompt_path`, `schema_path`, `output_path`). Launch ONE fresh, read-only Stage-4 subagent over `prompt_path` and `schema_path`, save its JSON to `output_path` (`<run_dir>/outputs/scrub_review.json`), and re-run `retry_commit_command`.
- For Scrub-flagged sessions, `commit` verifies residual screen cleanliness, records per-record `scrub_impact` (keeping untouched sentences `verbatim` while marking generalized/masked records `not verbatim (scrubbed)`), and projects ONLY one sanitized activity note episode plus surviving non-leaking records.

`commit` verifies `source_pin` integrity, resolves every span via `evidence_spans.py`, validates and accepts each layer (`records.validate`, `records.verbatim`, `records.accept`, `layer_standing.expand`, `combine_layers`, `increment.restrict` when `mode == "grown"`), routes any refused records visibly to `review_queue`, and projects accepted records into Neo4j (`wary_review = 'code-checked, not reviewed'`).

### 4. Report back concisely

Report:
- Source ref and mode (`new`, `grown`, or `unchanged`),
- Accepted and refused record counts per lens (plus review-queue path if any record was refused, and `scrub_report` summary if scrubbed),
- Projection status and target group.

## Zero-API / Zero-GPU Setup (CPU ONNX Nomic Fallback)

Users with a suitable GPU should run a local GPU runtime (`llama-server`, Ollama, or LM Studio) or BYOM first. When a laptop has **no suitable GPU** and no metered `OPENAI_API_KEY`, pair Wary's in-process CPU ONNX Nomic embedder (`768` dimensions) with signed-in `claude-seat` or `codex-seat` nightly capture, or run `wary-capture` on demand:

1. Install the local extra (`pip install "wary-engine[local]==1.0.1"` or `pip install "dist/wary_engine-1.0.1-py3-none-any.whl[local]"`) and run `wary setup --download-cpu-onnx` to fetch `nomic-embed-text-v1.5` (`model_quantized.onnx` + `tokenizer.json`) and `ms-marco-MiniLM-L6-v2` into your private Wary `models/` folder and set `embedder.local.backend: onnx` in `config/wary.yaml`.
2. Alternatively, if you already run `llama-server` on loopback (`--embeddings --port 18081 -m nomic-embed-text-v1.5.f16.gguf`), leave `embedder.local.backend: http` (default).
3. Set `WARY_PROFILE=local`, `WARY_LOCAL_NEO4J_URI`, `WARY_LOCAL_NEO4J_DATABASE`, and `WARY_LOCAL_GROUP`. On the **very first write** to a fresh empty local Neo4j database sharing `NEO4J_URI`, also set `WARY_LOCAL_ALLOW_EMPTY_REBUILD=1` (once initialized, remove it). Never mix HTTP GGUF (`768`), ONNX (`768`), and API (`1536`) embedding spaces in the same Neo4j database (`runtime_profile.py` enforces this boundary automatically).
