---
name: wary-util-onboard
description: "Guide a new user through first-time Wary Engine setup: inspect hardware and installed harnesses, configure device-appropriate model defaults, verify confidential screening rules in data/screen.txt, set up Neo4j and nightly scheduled capture, connect clients with trusted read-only MCP and turn-time hooks, and verify live recall."
---

# Wary first-time onboarding (`wary-util-onboard`)

Walk a new user from a fresh Wary Engine checkout to their first verified, source-backed recall and quiet control without leaking confidential material or attaching to an unapproved graph.

## Non-Negotiable Rules

1. **Configure screening locally before admitting any transcript.** Never ask the user to type confidential client, matter, or project names into AI chat. Tell them to run `wary setup --screen` in their own terminal (or edit `data/screen.txt` locally) to add confidential rules or explicitly confirm no confidential rules are needed (`policy: no-confidential-rules`) before running `wary admit --approve`, `wary schedule configure --approve`, or any model call. Screening starts comments-only and fails closed with zero active rules unless that local confirmation is recorded or the human explicitly passes `--no-screen-rules` on manual commands (recorded in the admission/ingest receipt).
2. **Start on a disposable graph.** First onboarding always targets a fresh local Neo4j database, a `wary-dev-*` group (for example `wary-dev-walkthrough`), and a fresh identity registry (`data/state/identity-walkthrough`). Never attach to an existing durable group during onboarding.
3. **Keep human approvals explicit.** Never infer `--approve`, cloud transmission consent, positive `--dollars`/`--calls` ceilings, or durable-group authorization.
4. **Never print secrets or private screen terms.** Verify rule loading through `python -m wary.intake.scrub check` (`clean` / `flagged` and rule counts only) and never echo `.env` credentials or confidential names into logs or summaries.

## Workflow (7 Steps)

### 1. Check the checkout, Python environment, and inference posture

Discover the local inference setup before asking the user to choose a route. Run the checks yourself.

- Identify the graphics adapter. For NVIDIA, run `nvidia-smi --query-gpu=name,memory.total,memory.free --format=csv`. If that tool is absent, use `Get-CimInstance Win32_VideoController` on Windows, `system_profiler SPDisplaysDataType` on macOS, or `lspci` on Linux. Report unknown memory when the OS does not provide a reliable figure.
- Locate available runtimes such as `llama-server`, Ollama, and LM Studio with `Get-Command` or `command -v`. Inspect model directories named in the user's config, supplied storage, and the runtime's own model inventory. Look for the chat model, Nomic GGUF, and the MiniLM pair `model.onnx` and `tokenizer.json`. Limit file searches to those locations.
- Check configured loopback services with a short timeout. Read `/v1/models` on an OpenAI-compatible endpoint or `/api/tags` on Ollama. For the local embedding route, verify `llama-server` supports `/tokenize` and returns the configured embedding dimension using public text. Report the GPU, runtime, weights found on disk, models actually being served, and what is missing. Check device/offload information before claiming GPU acceleration.

Then inspect the installation:

- Install the prebuilt wheel into `<WARY_ROOT>/.venv` from PyPI (`python -m pip install "wary-engine[local]==1.0.0a53"`) or from an extracted release ZIP (`python -m pip install "dist/wary_engine-1.0.0a53-py3-none-any.whl[local]"`; add `,keychain` if you want `keyring` OS credential vault support; avoid `pip install .` from a bare GitHub clone during alpha; if upgrading from `alpha.47` or earlier, run `python -m pip uninstall -y wary` first) and run `<WARY_VENV_BIN>/wary setup --init --install-skills`.
- Check effective environment overrides (`WARY_*`, `NEO4J_*`, `GRAPHITI_GROUP_ID`) so an ambient variable does not redirect to another database or group.
- Run read-only smoke checks (`wary setup --status --json` also reports `seat_auth` sign-in state for detected Claude/Codex CLIs):

```sh
wary preflight --status
wary hook status
wary serve --help
```

Use those observations to propose the route this machine can run. Confirm the intended model destination and spend with the user. If the user already selected a tier, verify its prerequisites directly.

- **Local GPU workstation (`--profile local`, recommended when a suitable GPU is present):** loopback quantized LLM + local Nomic embeddings (`768` dims) + MiniLM ONNX reranker (`$0` API spend, zero external data egress).
- **No-GPU laptop with Codex + Claude Code (`--profile local`):** `wary setup --init` defaults nightly extraction to signed-in Codex (`codex-seat`) and turn-time hook judging to fast Claude Haiku (`claude-seat`) with CPU ONNX embeddings (`wary setup --download-cpu-onnx`), and `--client all` wires both harnesses in one step.
- **No-GPU laptop with Claude Code only (`--profile local`):** `wary setup --init` defaults nightly extraction to Claude Sonnet and turn-time hook judging to Claude Haiku (`claude-seat`, zero extra API keys) paired with in-process CPU ONNX Nomic embeddings (`wary setup --download-cpu-onnx`).
- **No-GPU laptop with Codex only (`--profile local`):** `wary setup --init` defaults nightly extraction and hook judging to signed-in Codex (`codex-seat`) paired with in-process CPU ONNX Nomic embeddings.
- **API key (`--profile api --provider openai`):** hosted OpenAI-compatible inference and embeddings (`1536` dims) under hard `--dollars` and `--calls` caps.
- **BYOM:** any OpenAI-compatible endpoint configured in `config/wary.yaml` with an endpoint-scoped `api_key_env` (never reuse `OPENAI_API_KEY` on a non-OpenAI URL).

Check `wary setup --status --json` first to inspect `gpu`, `detected_clients`, and `recommended_routes`.

Record `owner.name`, `owner.slug` (keep stable after first ingest), `owner.aliases`, and `graphiti.group_id: wary-dev-walkthrough` in `config/wary.yaml`. Confirm a fresh local Neo4j >= 5.24 (`5.26 LTS` recommended; on macOS extract the 5.26 LTS tarball + Java 21 rather than unversioned `brew install neo4j`, which installs 2025/2026+ CalVer; managed via `wary database start --home PATH` on `bolt://127.0.0.1:19187`, or standalone Neo4j Desktop/Docker) answers `RETURN 1`. Never mix `768`-dim local embeddings and `1536`-dim API embeddings in the same database. For `--profile local`, set `WARY_LOCAL_NEO4J_URI`, `WARY_LOCAL_NEO4J_DATABASE`, and `WARY_LOCAL_ALLOW_EMPTY_REBUILD=1` on the very first write to a fresh empty local database (remove `WARY_LOCAL_ALLOW_EMPTY_REBUILD` once initialized).

### 2. Install Wary's bundled skills globally (if not already present)

Wary ships seven global skills under `skills/`: five daily-use skills (`wary-traverse`, `wary-loose-ends`, `wary-reorient`, `wary-capture`, `wary-case-study-flag`) and two utility skills (`wary-util-onboard`, `wary-util-chat-export`). So any fresh session in any workspace can invoke them automatically:

1. Run `wary setup --init --install-skills` (auto-detects the sole installed client; pass `--client all` to wire every detected harness together, or `--client codex|claude|antigravity|copilot|cursor|gemini-cli|windsurf` for one specific client). Setup copies durable kit files (including `skills/`, `docs/`, `example/`, `tools/chat-export/`, `screen/`, `README.md`, `AGENTS.md`, `Wary-Quick-Reference.pdf`, `Wary-Security-Guide.pdf`, `LICENSE`, `NOTICE`, `config/wary.yaml.example`) into `<WARY_ROOT>/kit/` so deleting the extracted ZIP folder never breaks skills or relative links. It always creates and populates `~/.agents/skills/` (the shared cross-client skills directory) from `<WARY_ROOT>/kit/skills/` (NTFS junctions on Windows, POSIX symlinks on macOS/Linux, auto-repairing broken links and cleaning unmodified retired skills) and also links native skill directories where required (`~/.codex/skills/` for Codex, `~/.gemini/config/skills/` for Antigravity unless already linked to `~/.agents/skills/`, `~/.codeium/windsurf/skills/` for Windsurf, and `~/.claude/skills/` for Claude Code when the `wary@wary` plugin is not enabled). Copilot, Cursor, and Gemini CLI load skills directly from `~/.agents/skills/`. When Claude Code has the `wary@wary` plugin enabled (installed by `wary connect`), Claude Code loads skills through the plugin and Wary removes managed standalone duplicates from `~/.claude/skills/` automatically without touching `~/.agents/skills/`.
2. **Hash-tracked upgrades:** Wary records SHA-256 digests of Wary-managed skills in `<WARY_ROOT>/kit/.wary-managed-skills.json`. Unmodified Wary-managed skills upgrade cleanly on future releases while genuinely user-customized skills are preserved and reported.

### 3. Populate confidential screening rules (`data/screen.txt`) [Required Gate]

**Confidentiality boundary (relay, never collect):** Never ask the user to paste confidential client, employer, counterparty, or matter names into an AI chat (chat messages can leave the machine via cloud model providers). Inspect readiness only through `wary setup --status --json`, which reports rule counts and file presence without printing private terms.

Tell the user directly to handle screening locally before admitting any source:

- Review and edit `<WARY_ROOT>/data/screen.txt` directly in a local editor, or run `wary setup --screen` in their own terminal (never inside agent chat).
- `wary setup --init` creates a comments-only `data/screen.txt` template with generic commented examples (fail-closed until configured):

```text
# Confidential screening rules (one entry per line; # starts a comment)
# Literal names match case-insensitively on alphanumeric boundaries:
# name: Example Client
# name: Project Horizon

# Regex patterns match case-insensitively across raw text and file paths:
# pattern: (?i)MATTER-[0-9]{4}

# Or, for personal installs with no confidential screening rules:
# policy: no-confidential-rules
```

Additional regex rules can also be supplied via `WARY_SCRUB_PATTERNS` (semicolon-separated or JSON array of regex strings). Explain clearly what screening covers: `wary.intake.scrub` screens the full raw session and source path (including discarded tool traffic) before extraction so flagged sessions never store verbatim raw episodes or sensitive strings; unless raw-tool hits are verified bit-for-bit by an operator `--screen-review`, flagged captures run the anonymized extraction pipeline (deterministic masking, masked extraction, and Stage-4 inference review, projecting one `sanitized_note` episode plus surviving non-leaking records with per-record `scrub_impact`). Screening is a deterministic engagement safeguard, not a universal PII detector.

**Fail-closed rule:** `python -m wary.intake.scrub check`, `wary admit --approve`, `wary preflight`, `wary ingest`, `wary ingest-live prepare`, `wary schedule configure --approve`, `wary schedule run`, and `wary exchange` refuse to run if `data/screen.txt` is missing or contains zero active rules without an explicit `policy: no-confidential-rules` confirmation. If the user has no confidential names or code patterns to screen, they can confirm that locally in `wary setup --screen` (writing `policy: no-confidential-rules`) or pass `--no-screen-rules` explicitly on manual commands (recorded in receipts and run status).

**Verify the rules parse and execute cleanly on the candidate suggested in Step 5 before admission:**

```sh
python -m wary.intake.scrub check "PATH_TO_SAMPLE_TRANSCRIPT"
```

- Exit `0` (`"status": "clean"`): rules loaded cleanly and the sample matched zero rules.
- Exit `1` (`"status": "flagged"`): rules loaded cleanly and flagged the sample; choose a clean starter transcript for onboarding or confirm how the user wants the flagged session handled.
- Exit `1` (`"category": "screen_configuration"`): `data/screen.txt` is missing, has zero active rules without `policy: no-confidential-rules`, or contains an invalid line/regex (every non-comment line must be `name:`, `pattern:`, or `policy: no-confidential-rules`). **Fix locally and re-verify before proceeding.**

### 4. Set up the browser-chat export bridge (optional, one-time manual browser click)

Ask whether the user also wants to export web conversations from `chatgpt.com`, `claude.ai`, `gemini.google.com`, or `muse.ai` into Wary Engine. If they decline, record `declined` and skip straight to Step 5.

Explain transparently why this step includes one manual click: **Chrome, Edge, and Brave intentionally block silent script installation of unpacked MV3 extensions.** The CLI automates Native Messaging host registration, while loading the unpacked extension is a one-time 10-second click by the user.

1. **Register the local Native Messaging host (`dev.wary.chat_export`) for Chrome, Edge, and Brave:**
   ```sh
   python tools/chat-export/install_bridge.py install --browser all --python "PATH_TO_VENV_PYTHON"
   ```
2. **Pause and prompt the user to load the unpacked extension** (give them the exact resolved path to `<checkout>/tools/chat-export/extension`):
   - Open `brave://extensions`, `chrome://extensions`, or `edge://extensions`.
   - Turn on **Developer mode**.
   - Click **Load unpacked** and select `<checkout>/tools/chat-export/extension`.
   - Wait for the user to confirm it is loaded before continuing.
3. **Verify live bridge connectivity and sign-in state** (ask which site(s) the user actually uses and check those via `--site chatgpt|claude|gemini|muse`, or omit `--site` only when all three background sites (`chatgpt`, `claude`, and `gemini`) are signed in; `muse` requires a visible foreground tab):
   ```sh
   python tools/chat-export/install_bridge.py status
   python tools/chat-export/cli.py status --site <site>
   ```
   - Exit `0`: bridge connected and target site(s) ready (confirm detected browser).
   - Exit `3`: extension not loaded yet or browser closed; resolve before continuing or explicitly defer.
   - Exit `4`: bridge connected, target site signed out (ask the user to sign in inside their browser; never handle credentials).
4. **Optional recurring daily pulls:** Only after `cli.py status --site <site>` returns `0`, ask whether the user wants a recurring daily incremental pull via their OS scheduler (for example `python tools/chat-export/cli.py bulk --site <site> --dest sources/exports/chat-export-YYYY-MM-DD --incremental --state-file data/runs/chat-export-state.json --update-state`), and reference [`wary-util-chat-export`](../wary-util-chat-export/SKILL.md) for usage and ChatGPT rate-limit rules.

### 5. Preview and admit one clean starter transcript

If the user has named a chat, use it. Otherwise, offer a recent completed human chat from the active harness. Use timestamps and native session metadata to skip the current chat and automated or subagent sessions. Screen the candidate with Step 3. If the user wants a different chat, offer the next one. For the recall demonstration, identify an actual correction or decision in the approved source before choosing the follow-up question. [Supported transcript formats](../../docs/INSTALL-HUMAN.md#4-choose-a-source-adapter-format)

Preview first and confirm the native identity, message count, and SHA-256 with the user before passing `--approve`:

```sh
wary admit --kind <kind> --path "PATH_TO_TRANSCRIPT"
wary admit --kind <kind> --path "PATH_TO_TRANSCRIPT" --approve
wary preflight --details data/walkthrough-preflight.json
```

Preview resolved inference routes and cost/call caps before dispatching model calls:

- **Local or Hosted/BYOM batch extraction:** run `wary ingest ... --dry-run` with explicit `--profile`, `--provider`, `--group wary-dev-walkthrough`, `--registry data/state/identity-walkthrough`, `--ref <kind>:<id>`, and an approved `--calls` cap and `--dollars` ceiling (use `0` for local-only work) (see [Agent installation playbook](../../docs/INSTALL-AGENT.md#ingest-and-read-back) and [OpenAI walkthrough](../../docs/INSTALL-HUMAN.md#use-openai-with-a-personal-graph)).

### 6. Run bounded trial ingestion and verify readback

Only after the user approves the exact resolved route and limits, remove `--dry-run` and run the bounded one-source ingest (add `--manual-review` if the user wants governing/principles layers to pause for manual edits).

Check the outputs:

```sh
wary preflight --status --run data/runs/walkthrough
```

Verify:

- `data/runs/walkthrough/status.json` (source outcome and any held items in the review queue),
- `data/runs/walkthrough/budget.jsonl` and `model-receipts.jsonl` (served model provenance and actual spend on `--profile api`),
- Neo4j `SHOW INDEXES` reports Wary indexes `ONLINE`,
- At least one published claim and its supporting source episode read back cleanly.

### 7. Connect the client, enable nightly scheduled capture, and verify live recall

1. Start `wary database start` + `wary serve` on `127.0.0.1:18090` (and run `wary database autostart` so both start silently at sign-in), then verify `http://127.0.0.1:18090/health` reports the configured database and group.
2. Run `wary connect --register-hook` (auto-selecting the sole detected client, or passing `--client all` across detected harnesses) to register the loopback read-only MCP endpoint (`http://127.0.0.1:18090/mcp/`), write read-only MCP auto-approval trust where supported (`mcp__wary__*` and `mcp__plugin_wary_wary__*` in Claude Code, `default_tools_approval_mode = "auto"` in Codex, `mcpServers.wary.trust = true` in Gemini CLI; `--no-trust-mcp` to opt out), and merge the client prompt hook cleanly on `claude`, `codex`, and `gemini-cli` without overwriting existing hooks (`cursor`, `windsurf`, and `copilot` register MCP + global skills without a prompt-hook adapter). If a client harness restricts agents from editing its own settings file, ask the user to run `wary connect --register-hook` once in their terminal.
3. **Set up automatic nightly scheduled capture (30-day lookback, daily-capped default):** Preview and, with user approval, authorize the user's native chat folder(s) (`codex=...`, `claude-code=...`) with Wary's default 30-day lookback window, 20-source per-run cap, and daily spend/call caps, then register the OS nightly task so memory stays fresh automatically without manual `/wary-capture` runs:
   ```sh
   wary schedule configure --source <kind>=<folder> --registry data/state/identity-walkthrough --profile local --dollars 0 --calls 80 --approve
   wary schedule autostart
   ```
   *(Pass `--all-history` only if the user explicitly wants to scan older history beyond the default 30-day monthly window.)*
4. Run `wary hook status`. On fresh no-GPU installs where `wary setup --init` configured `llm.role_routes.selector` (`claude-seat` Haiku or `codex-seat`), judged turn-time recall is enabled automatically without extra flags. For a hosted selector, explain that the current prompt, recent chat text, and candidate memories can reach the provider, and configure the [shared reader and hook budget](../../docs/OPERATOR.md#share-an-api-budget-with-the-reader) if capping paid recall.
5. Verify in a fresh chat:
   - **Relevant recall:** ask a natural question that relies on the ingested decision without repeating the answer; confirm the reply applies it and inspect the turn's hook receipt plus `get_source_episodes`.
   - **Quiet control:** in a second fresh chat, ask a genuinely unrelated question; confirm the receipt reports `no-match` with zero records injected.
   - **Service-down check (optional during deep QA):** stop `wary serve`, verify the hook fails open without blocking the chat, then restart `wary serve`.

## Onboarding Handoff

Summarize without secrets or raw screen patterns:

```text
Checkout / Python env:
Global skills installed/linked:
Inference profile & provider:
Screening gate (data/screen.txt): configured (<N> names, <M> patterns) / explicitly deferred; scrub check exit code:
Browser chat-export bridge: verified (<browser>, exit 0) / declined / deferred (awaiting Load unpacked)
Disposable Neo4j target / group / registry:
Starter source ref & SHA-256 prefix:
Trial ingest outcome & spend (budget.jsonl):
Recall / quiet control / service-down checks:
Next step: authorize a durable group in data/state/destinations.json (see docs/OPERATOR.md)
```

For promoting to a durable group, refresh, backup/recovery, and source withdrawal after onboarding succeeds, continue with the [Operator guide](../../docs/OPERATOR.md#authorize-a-durable-group).
