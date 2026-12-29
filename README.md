# Wary Engine

**One Private Memory Across Your AI Tools** ([waryengine.com](https://waryengine.com/))

One local memory shared across Claude Code, Codex, Antigravity, and MCP so fresh chats inherit your past decisions and corrections, backed by exact quotes from your own transcripts.

Reasoning models and coding tools turn over every few months; your decisions, corrections, and working standards compound over years. Vendor-bundled chat memory, flat markdown files, and RAG over LLM-summarized transcripts leave unverified summaries and raw similarity in charge of what you meant. **Wary Engine separates verified memory from the model** behind a local Neo4j/Graphiti graph, deterministic verbatim span checks, a turn-time prompt hook, and a read-only MCP server (`12` typed core tools with saved links enabled, `~2.4k` Turn-1 tokens; `--tool-profile full` adds `traverse_graph` and 5 legacy Graphiti read tools).

Wary can use local GPU models, a signed-in Claude Code (`claude-seat`) or Codex (`codex-seat`) account, or a configured hosted provider. Extraction and recall judging are configured per role based on your device and installed harnesses, with explicit call and API-dollar limits. [Model qualification and reference measurements](docs/BENCHMARKS.md)

**One cross-platform release (`v1.0.0` / `1.0.0`):** install the prebuilt universal wheel from PyPI (`wary-engine[local]==1.0.0`) or extract the release ZIP on Windows, macOS, or Linux, read the one-page [End-User Quick Reference (PDF)](Wary-Quick-Reference.pdf) and [Security & Scrubbing Architecture (PDF)](Wary-Security-Guide.pdf), try the offline example (`wary example` or `python example/run.py`), and hand setup to your AI agent ([AGENTS.md](AGENTS.md)) or run the `wary` commands below. [Version numbers and prereleases](docs/VERSIONING.md)

---

## Why Keep Memory Outside the Model

| Dimension | Bundled Chat Memory / Flat `MEMORY.md` | Wary Engine |
|---|---|---|
| **Portability** | Export and maintain history or notes across tools | Local Neo4j graph behind read-only MCP + hooks; swap harnesses and models freely |
| **Attribution** | Blends AI suggestions with user decisions | Separates actor role, stance, and exact source bytes mechanically |
| **Change over time** | Silent recency overwrite or stale accumulation | Explicit `replaces`, `refines`, and `suspends` links preserving history and unchanged criteria |
| **Footprint & silence** | Loads whole files eagerly or injects lookalikes | Compact core MCP profile; bounded turn selector stays quiet when nothing applies |
| **Retrieval depth** | One flat lookup or manual copy-paste | Turn hook handles fast 1-hop grounding; [`wary-traverse`](skills/wary-traverse/SKILL.md) handles multi-hop reconstruction |

---

## How Wary Works in Practice

### 1. Automatic Turn-Time Recall (`wary hook`)
Once wired into Claude Code, Codex, or Gemini CLI (`BeforeAgent` hook) via `wary connect --register-hook` (or Antigravity via its [hook setup](docs/INSTALL-AGENT.md#other-clients); Cursor, Windsurf, and Copilot use MCP + global skills), turn-time recall is enabled across all chats by default (`wary hook on` enables all chats, `wary hook off` pauses, and `wary hook forget && wary hook arm 1` isolates a single chat for A/B checks). On every eligible turn, Wary classifies what helps under three jobs:
- **Answer it:** a direct prior decision, ruling, or correction on this exact topic.
- **Ground it:** the subject's current state and history across prior threads.
- **Govern it:** standing preferences and lessons learned that shape how you want this class of work handled.

When nothing in the graph improves the turn, the hook stays silent. If the local MCP reader is offline, the hook fails open cleanly without blocking your chat. The following condensed historical illustration (captured while building Wary Engine on `2026-09-17`) shows how the evidence block (`wary/recall/hook_render.py`) keeps derived summaries, actor attribution, and exact source bytes visibly separate:

```text
<wary-memory status="memory">
[K1] CORRECTION - derived statement: Verify exact source wording in code instead of letting a model paraphrase a quote.
  actor: owner (user), stance: stated
  source: claude-web (2026-09-17), message 27
  evidence: verbatim: "You're telling me An AI with access to code can't perform a substring search?"
</wary-memory>
```

A maintained `AGENTS.md` works well inside one tidy repository, but working judgment spans months across tools and rarely lands in formal decision logs. When a fresh session is asked to weigh a vendor, draft an email, or pick a local model, the hook surfaces the standing standards and prior corrections that bear on that work, not keyword hits on the word "draft."

### 2. Deliberate Deep Recall (`wary-traverse` + Read-Only MCP)
A compact turn hook is built for speed, not full project archaeology. When you want an agent to reconstruct a multi-session decision chain, audit how a position evolved, or pull every open question on a project, invoke [`wary-traverse`](skills/wary-traverse/SKILL.md). It walks the graph through Wary's loopback, group-pinned, read-only MCP server (`wary serve`): resolving entities and aliases, following project links, pulling historical and superseded claims (`history=true`, `before=...`), and reading back exact source episodes and surrounding message windows.

### 3. Feeding the Memory (Automatic Nightly Capture + Browser Export + Optional Live Capture)
Wary ingests conversations continuously across your workflow, not just one IDE:
- **Automatic nightly scheduled capture (`wary schedule configure` + `wary schedule autostart`):** The seamless default. Approve your session folders once and Wary captures new and updated chats automatically every night on a bounded 30-day monthly default lookback (`--max-sources 20` per run, expandable via `--all-history`), takes a fresh backup, and runs bounded reconciliation plus read-only currency review staging (`--currency judge`, never auto-applied) under the same shared daily allowance.
- **Browser chat exporter ([`tools/chat-export/`](tools/chat-export/README.md) · [`wary-util-chat-export`](skills/wary-util-chat-export/SKILL.md)):** Chrome, Edge, and Brave MV3 extension plus local CLI for exporting single threads or incremental bulk pulls from ChatGPT, Claude, Gemini, Muse, and Antigravity Remote without cookies ever leaving the signed-in browser tab.
- **Optional immediate live capture ([`wary-capture`](skills/wary-capture/SKILL.md) · `wary ingest-live`):** Optional shortcut to commit a finished work stretch immediately inside your active harness instead of waiting for the nightly run, at `$0` extra API cost.
- **Native coding & official exports:** Codex, Claude Code, Antigravity, Gemini CLI, and official ChatGPT/Claude archive exports.
- **Confidential screening & explicit approval:** Every source is screened locally against your own confidential names and regex rules (`data/screen.txt`) and byte-pinned by SHA-256 before anything is extracted or sent to a model. Screening starts fail-closed until you confirm rules with your onboarding agent, edit `data/screen.txt`, or run `wary setup --screen` (or confirm `policy: no-confidential-rules` for personal use).

### 4. Flagging Moments, Reorienting Threads & Tracking Loose Ends
- **Reorienting long threads ([`wary-reorient`](skills/wary-reorient/SKILL.md)):** Recover direction, unfinished commitments, verified state, and ownership after topic shifts, handoffs, or compaction.
- **Loose-ends review ([`wary-loose-ends`](skills/wary-loose-ends/SKILL.md)):** Surface unfinished commitments, stalled handoffs, and unresolved threads across tools (`wary loose-ends`) so open loops do not vanish between chats.
- **Live moment capture ([`wary-case-study-flag`](skills/wary-case-study-flag/SKILL.md)):** Flag sharp corrections, decisions, unresolved thinking, or strong reactions during live conversation as evidence-linked observations (`wary case-studies`).

### 5. Operator Tools for Long-Lived Memory
Keeping a long-lived graph trustworthy takes more than appending nodes. The [operator workflows](docs/OPERATOR.md) support reviewed temporal transitions (`replaces`, `refines` preserving both what changed and what remains, `suspends`), entity deduplication and reconciliation, reversible structural folds, verified scratch-restore backups, one-way read-only OKF/Markdown exports (`wary export --format okf|markdown`), and source withdrawal.

---

## Founding Principles, Built Into Code

Six directives from [docs/PRINCIPLES.md](docs/PRINCIPLES.md) shape the architecture directly:

1. **Never bear false witness (Zero-trust attribution).** Never put words in a person's mouth, turn a model's suggestion into a user decision, or pass off a paraphrase as exact source text. `wary/extract/evidence_spans.py` validates numbered span bounds and slices exact bytes from admitted transcripts, refusing unanchored citations mechanically.
2. **Judgment where judgment belongs, code where code belongs.** Complex law is not the optimal solution; situational judgment needs room to breathe, while verifiers need hard determinism. Code enforces bytes, spans, scopes, spend caps, target-pinned checkpoints, and reversible folds; models handle judgment grounded in evidence, and **unknown is a valid answer**.
3. **Reconcile and grow; explicit supersession.** Repeating one requirement strengthens it rather than silently dropping unmentioned criteria. Changing course requires an explicit, recorded transition, never silent recency override.
4. **Relevance is not authority.** Context alone is not everything: a true historical snippet can still distort today's task. A per-group entity/alias catalog plus hybrid search feeds a bounded turn selector where prior decisions beat lexical lookalikes and silence beats noise.
5. **Corrections over sycophancy.** Optimizing purely for immediate user approval builds a sycophancy engine, and acknowledging a correction is not proof that later behavior changed. Wary keeps raw evidence, explicit owner feedback, and derived weights separate, capturing both hard corrections and moments of earned delight without treating silence as ratification.
6. **Native, not invoked. Brain, not factory.** Memory equips the agent automatically instead of adding a manual retrieval chore, pays indexing cost in downtime rather than at the prompt, and stays distinct from execution so an agent never grades its own homework.

---

## Quickstart

Hand this repository or extracted release ZIP to your local AI agent and point it at **[AGENTS.md](AGENTS.md)** (or run the 3 steps below directly). Requires **Python 3.11+**, **Java 21**, and a local **Neo4j 5.24+** (5.26 LTS or Docker) graph; choose local GPU, signed-in harness, or hosted BYOM routes in `config/wary.yaml` with zero code changes.

### 1. Try offline (zero setup)

```sh
python example/run.py
```

Runs the fictional [Lantern Seed Library handoff](example/Lantern-handoff.md) and verifies its [source receipt](example/Lantern-source-receipt.md) offline (after installing, run `wary example`).

### 2. Install & initialize (`Windows`, `macOS`, or `Linux`)

```sh
python -m venv "<WARY_ROOT>/.venv"
# Install from PyPI (recommended), from a release ZIP wheel, or with `pip install .` on a clone:
"<WARY_VENV_PYTHON>" -m pip --disable-pip-version-check install "wary-engine[local]==1.0.0"
"<WARY_VENV_BIN>/wary" setup --init --install-skills
"<WARY_VENV_BIN>/wary" database start --home "PATH_TO_NEO4J"
"<WARY_VENV_BIN>/wary" setup --download-cpu-onnx
"<WARY_VENV_BIN>/wary" database init-embeddings
```

Fresh installs default `config/wary.yaml` to `group_id: wary-memory`. Authorize `wary-memory` in `data/state/destinations.json` ([Authorize a durable group](docs/OPERATOR.md#authorize-a-durable-group)) before enabling durable capture, or for a disposable first trial set `group_id: wary-dev-walkthrough` in `config/wary.yaml` (and pass `--group wary-dev-walkthrough` to `wary schedule configure`) so writer and reader share one group.

### 3. Connect & enable nightly capture

```sh
"<WARY_VENV_BIN>/wary" database autostart
# Start the read-only reader in the current session (on Windows, `Start-ScheduledTask -TaskName "Wary Services"` or `wary serve --transport http --host 127.0.0.1 --port 18090`), then connect:
"<WARY_VENV_BIN>/wary" connect --register-hook
# After configuring data/screen.txt (via your agent or `wary setup --screen`) and authorizing `wary-memory`
# in data/state/destinations.json (or pass --group wary-dev-walkthrough --registry data/state/identity-walkthrough for a disposable trial):
"<WARY_VENV_BIN>/wary" schedule configure --source <kind>=<folder> --registry data/state/identity --profile local --dollars 0 --calls 80 --approve
"<WARY_VENV_BIN>/wary" schedule autostart
```

Verify live recall by asking a fresh chat a question requiring a prior decision, then checking an unrelated quiet control. See **[Installation and client reference](docs/OPERATOR.md#installation-and-client-reference)** for multi-client flags (`--client all`), local GPU / CPU ONNX / hosted BYOM routing, OS keychain storage, PowerShell quoting, upgrading from older builds, and the offline `pytest` suite.

> **No local clone yet?** Open your desktop AI app (Antigravity, Claude Desktop Code tab, ChatGPT Desktop Codex mode, Claude Code, Codex CLI, or Gemini CLI) and optionally paste `Read https://waryengine.com/install.md and help me install Wary Engine.` (browser tabs cannot install local software; see the [web install guide](https://waryengine.com/install/) for desktop app links).

[Quick Reference (PDF)](Wary-Quick-Reference.pdf) · [Security & Scrubbing Guide (PDF)](Wary-Security-Guide.pdf) · [Install overview](docs/INSTALL.md) · [Agent playbook](docs/INSTALL-AGENT.md) · [Guided onboarding skill (`wary-util-onboard`)](skills/wary-util-onboard/SKILL.md)

---

## Documentation

[Quick Reference (PDF)](Wary-Quick-Reference.pdf) · [Security & Scrubbing Guide (PDF)](Wary-Security-Guide.pdf) · [Founding Principles](docs/PRINCIPLES.md) · [Architecture](docs/ARCHITECTURE.md) · [Model Qualification](docs/BENCHMARKS.md) · [Versioning](docs/VERSIONING.md) · [Changelog](CHANGELOG.md) · [Contributing](CONTRIBUTING.md) · [Operator Guide](docs/OPERATOR.md) · [Record Contract](docs/RECORD-CONTRACT.md) · [Memory Exchange](docs/EXCHANGE.md) · [Chat Export](tools/chat-export/README.md) · [Security Policy](SECURITY.md) · [Notice](NOTICE) · [License (Apache-2.0)](LICENSE)

<!-- mcp-name: io.github.wary-engine/wary-engine -->
