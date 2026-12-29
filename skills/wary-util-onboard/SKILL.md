---
name: wary-util-onboard
description: "Guide a new user through first-time Wary Engine setup: inspect hardware and installed harnesses, configure device-appropriate model defaults, verify confidential screening rules in data/screen.txt, set up Neo4j and nightly scheduled capture, connect clients with trusted read-only MCP and turn-time hooks, and verify live recall."
---

# Wary first-time onboarding (`wary-util-onboard`)

Walk a new user from a fresh Wary Engine checkout to their first verified, source-backed recall and quiet control without leaking confidential material or attaching to an unapproved graph.

## Non-Negotiable Rules

1. **Configure screening with clear examples and confirmation before admitting any transcript.** Walk the user through `data/screen.txt` directly in chat (do not pop up a terminal or kick them out to `wary setup --screen` by default): give concrete examples of what to enter, convert their plain-English descriptions into validated `name:` / `pattern:` regex rules, show the full proposed block back with a plain-English explainer for every rule, and write `data/screen.txt` only after they confirm. Mention once that if they have strict NDA literal names they cannot type into a cloud chat, they can provide a fake format example for regexes and add those private `name:` lines locally in `data/screen.txt` (or optional `wary setup --screen`). Screening starts comments-only and fails closed with zero active rules until rules are active or the user explicitly confirms `policy: no-confidential-rules` (or passes `--no-screen-rules` on manual commands).
2. **Authorize one personal graph cleanly (disposable sandbox optional).** Fresh `wary setup --init` defaults `config/wary.yaml` to `group_id: wary-memory`. Confirm `owner.name` and `owner.slug` with the user, get explicit authorization, and run `wary setup --authorize-group wary-memory` so onboarding ingest, scheduled capture, and recall land directly in `wary-memory` + `data/state/identity` without a throwaway split-group migration. Use a disposable `wary-dev-*` group (for example `wary-dev-walkthrough` + `data/state/identity-walkthrough`) only when the user explicitly requests a throwaway trial or is testing against an existing production database.
3. **Keep human approvals explicit.** Never infer `--approve`, cloud transmission consent, positive `--dollars`/`--calls` ceilings, or durable-group authorization.
4. **Store passwords and API keys in the OS credential vault, never `.env` or chat.** Whenever a user needs to set a Neo4j password (`NEO4J_PASSWORD`) or provider API key (`OPENAI_API_KEY`, `XAI_API_KEY`, `OPENROUTER_API_KEY`, etc.), launch `wary setup --secrets --window --key <NAME>` so a dedicated local terminal window pops up for them to paste or type once straight into Windows Credential Manager / OS Keychain (and automatically removes any stale plaintext copy from `.env`). Never ask for passwords/API keys in chat, never write them to `.env`, and never echo secrets or private screen terms into logs or summaries.

## Workflow (7 Steps)

### 1. Check the checkout, Python environment, and inference posture

Discover the local inference setup before asking the user to choose a route. Run the checks yourself.

- Identify the graphics adapter. For NVIDIA, run `nvidia-smi --query-gpu=name,memory.total,memory.free --format=csv`. If that tool is absent, use `Get-CimInstance Win32_VideoController` on Windows, `system_profiler SPDisplaysDataType` on macOS, or `lspci` on Linux. Report unknown memory when the OS does not provide a reliable figure.
- Locate available runtimes such as `llama-server`, Ollama, and LM Studio with `Get-Command` or `command -v`. Inspect model directories named in the user's config, supplied storage, and the runtime's own model inventory. Look for the chat model, Nomic GGUF, and the MiniLM pair `model.onnx` and `tokenizer.json`. Limit file searches to those locations.
- Check configured loopback services with a short timeout. Read `/v1/models` on an OpenAI-compatible endpoint or `/api/tags` on Ollama. For the local embedding route, verify `llama-server` supports `/tokenize` and returns the configured embedding dimension using public text. Report the GPU, runtime, weights found on disk, models actually being served, and what is missing. Check device/offload information before claiming GPU acceleration.

Then inspect the installation:

- Install the prebuilt wheel into `<WARY_ROOT>/.venv` from PyPI (`python -m pip install "wary-engine[local]==1.0.1"`), from an extracted release ZIP (`python -m pip install "dist/wary_engine-1.0.1-py3-none-any.whl[local]"`), or from a clone (`python -m pip install ".[local]"`; Windows Credential Manager and macOS Keychain work natively, add `,keychain` on Linux if you want `keyring` OS credential vault support; if upgrading from `alpha.47` or earlier, run `python -m pip uninstall -y wary` first) and run `<WARY_VENV_BIN>/wary setup --init --install-skills`.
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

Record `owner.name`, `owner.slug` (keep stable after first ingest), `owner.aliases`, and confirm `graphiti.group_id: wary-memory` in `config/wary.yaml`. Once the user explicitly approves their personal graph destination, run `wary setup --authorize-group wary-memory` (records owner approval in `data/state/destinations.json` cleanly; use `wary-dev-walkthrough` only if the user explicitly requests a disposable trial). Confirm a fresh local Neo4j >= 5.24 (`5.26 LTS` recommended; on Windows when `winget` is blocked or admin is unavailable, download the official Adoptium Temurin 21 portable ZIP from `https://adoptium.net/temurin/releases/?version=21` and extract it into `%LOCALAPPDATA%\Wary\vendor\jdk`, which `wary database start` and `autostart` auto-detect without system `PATH` edits, or pass `--java-home PATH`; if running through Codex on Windows hits a Java NIO loopback socket error, see [Troubleshooting Windows Java startup through Codex](../../docs/INSTALL-AGENT.md#troubleshooting-windows-java-startup-through-codex); on macOS extract the 5.26 LTS tarball + Java 21 rather than unversioned `brew install neo4j`, which installs 2025/2026+ CalVer; managed via `wary database start --home PATH` on `bolt://127.0.0.1:19187`, or standalone Neo4j Desktop/Docker) answers `RETURN 1`. For Wary-managed `wary database start`, letting Wary auto-generate a strong random password straight into Windows Credential Manager / macOS Keychain is the recommended zero-friction default (zero `.env` plaintext and no password to invent or remember). Whenever the user needs to enter an existing standalone Neo4j password, choose a custom password, or store a BYOM/OpenAI API key, run `wary setup --secrets --window --key <NAME>` so a dedicated terminal window pops up for a single paste/entry straight into Credential Manager / OS Keychain (never `.env` or chat). Never mix `768`-dim local embeddings and `1536`-dim API embeddings in the same database. For `--profile local`, set `WARY_LOCAL_NEO4J_URI`, `WARY_LOCAL_NEO4J_DATABASE`, and `WARY_LOCAL_ALLOW_EMPTY_REBUILD=1` on the very first write to a fresh empty local database (remove `WARY_LOCAL_ALLOW_EMPTY_REBUILD` once initialized).

### 2. Install Wary's bundled skills globally (if not already present)

Wary ships seven global skills under `skills/`: five daily-use skills (`wary-traverse`, `wary-loose-ends`, `wary-reorient`, `wary-capture`, `wary-case-study-flag`) and two utility skills (`wary-util-onboard`, `wary-util-chat-export`). So any fresh session in any workspace can invoke them automatically:

1. Run `wary setup --init --install-skills` (auto-detects the sole installed client; pass `--client all` to wire every detected harness together, or `--client codex|claude|antigravity|copilot|cursor|gemini-cli|windsurf` for one specific client). Setup copies durable kit files (including `skills/`, `docs/`, `example/`, `tools/chat-export/`, `screen/`, `README.md`, `AGENTS.md`, `Wary-Quick-Reference.pdf`, `Wary-Security-Guide.pdf`, `LICENSE`, `NOTICE`, `config/wary.yaml.example`) into `<WARY_ROOT>/kit/` so deleting the extracted ZIP folder never breaks skills or relative links. It always creates and populates `~/.agents/skills/` (the shared cross-client skills directory) from `<WARY_ROOT>/kit/skills/` (NTFS junctions on Windows, POSIX symlinks on macOS/Linux, auto-repairing broken links and cleaning unmodified retired skills) and also links native skill directories where required (`~/.codex/skills/` for Codex, `~/.gemini/config/skills/` for Antigravity unless already linked to `~/.agents/skills/`, `~/.codeium/windsurf/skills/` for Windsurf, and `~/.claude/skills/` for Claude Code when the `wary@wary` plugin is not enabled). Copilot, Cursor, and Gemini CLI load skills directly from `~/.agents/skills/`. When Claude Code has the `wary@wary` plugin enabled (installed by `wary connect`), Claude Code loads skills through the plugin and Wary removes managed standalone duplicates from `~/.claude/skills/` automatically without touching `~/.agents/skills/`.
2. **Hash-tracked upgrades:** Wary records SHA-256 digests of Wary-managed skills in `<WARY_ROOT>/kit/.wary-managed-skills.json`. Unmodified Wary-managed skills upgrade cleanly on future releases while genuinely user-customized skills are preserved and reported.

### 3. Populate confidential screening rules (`data/screen.txt`) [Required Gate]

**Lead this step interactively in chat (do not pop open a terminal or bounce the user to `wary setup --screen` by default).** Follow this five-part flow before writing `<WARY_ROOT>/data/screen.txt`:

1. **Explain what Scrub does and give concrete examples of what they can input.** Before asking for input, tell the user that `wary.intake.scrub` checks every raw transcript and file path before extraction so flagged sessions are held out of verbatim capture and run through anonymized extraction (masking + masked extraction + Stage-4 review, projecting a single `sanitized_note` plus surviving non-leaking records). Give concrete examples across categories so they know what belongs in `data/screen.txt`:
   - **Literal names (`name:`):** client, employer, or counterparty names, internal project codenames, or personal names (for example `Acme Corp`, `Project Falcon`). Literal names match case-insensitively on alphanumeric boundaries.
   - **Code / ID / domain patterns (`pattern:`):** matter, case, project, or ticket numbers (for example "codes like `MATTER-1234`" or "`PRJ` followed by 5 digits, except placeholder `PRJ00000`"), private email domains (for example `@clientdomain.com`), or account/reference formats.
   - **Nothing confidential (personal install):** they can say "none" to record `policy: no-confidential-rules`.
2. **Give one brief NDA privacy caveat (not a forced terminal bounce):** tell them that if they have strict NDA literal names they cannot type into a cloud chat, they can describe the *format* with a fake example (like `XX12345`) so you can build the regex here, and paste only those private literal `name:` lines directly into `<WARY_ROOT>/data/screen.txt` (or run optional `wary setup --screen`) afterward. Otherwise, they can describe everything in plain English right in chat.
3. **Convert their plain-English input into validated `name:` / `pattern:` rules:** translate what they describe into clean `name:` lines and well-bounded `pattern:` regexes (for example using `(?i)` and alphanumeric boundaries `(?<![A-Za-z0-9])...(?![A-Za-z0-9])` or `\b` plus negative lookaheads for placeholder exclusions when asked). Compile-check every regex via `wary.intake.scrub._compile_pattern` before showing it back so invalid syntax never reaches the user.
4. **Show the complete proposed rule block back with a plain-English explainer before locking in:** present the exact lines you plan to write to `<WARY_ROOT>/data/screen.txt`, and for **each rule** include:
   - a plain-English explanation of what it catches (with 1-2 concrete example matches), and
   - what it avoids (case-insensitivity, boundary behavior, and any exclusions).
   Ask explicitly: **"Want me to lock these rules into `<WARY_ROOT>/data/screen.txt`, or tweak anything first?"** Do not write the file or move to Step 4 until they confirm.
5. **Lock in and verify:** once confirmed, write `<WARY_ROOT>/data/screen.txt` (never printing private terms back into later logs or handoff summaries; if they kept strict NDA literal names local, write the confirmed `pattern:` rules and pause for them to add their literal `name:` lines locally and say "ready"). Confirm rule count and clean parsing with `wary setup --status --json`.

Reference file syntax (`<WARY_ROOT>/data/screen.txt`):

```text
# Confidential screening rules (one entry per line; # starts a comment)
# Literal names match case-insensitively on alphanumeric boundaries:
# name: Acme Corp
# name: Project Falcon

# Regex patterns match case-insensitively across raw text and file paths:
# pattern: (?i)\bMATTER-[0-9]{4}\b
# pattern: (?i)@clientdomain\.com\b

# Or, for personal installs with no confidential screening rules:
# policy: no-confidential-rules
```

Additional regex rules can also be supplied via `WARY_SCRUB_PATTERNS` (semicolon-separated or JSON array of regex strings). Screening is a deterministic engagement safeguard, not a universal PII detector.

**Fail-closed rule:** `python -m wary.intake.scrub check`, `wary admit --approve`, `wary preflight`, `wary ingest`, `wary ingest-live prepare`, `wary schedule configure --approve`, `wary schedule run`, and `wary exchange` refuse to run if `data/screen.txt` is missing or contains zero active rules without an explicit `policy: no-confidential-rules` confirmation (or explicit `--no-screen-rules` on manual commands, recorded in receipts).

**Verify the rules parse and execute cleanly on the candidate suggested in Step 5 before admission:**

```sh
python -m wary.intake.scrub check "PATH_TO_SAMPLE_TRANSCRIPT"
```

- Exit `0` (`"status": "clean"`): rules loaded cleanly and the sample matched zero rules.
- Exit `1` (`"status": "flagged"`): rules loaded cleanly and flagged the sample; choose a clean starter transcript for onboarding or confirm how the user wants the flagged session handled.
- Exit `1` (`"category": "screen_configuration"`): `data/screen.txt` is missing, has zero active rules without `policy: no-confidential-rules`, or contains an invalid line/regex (every non-comment line must be `name:`, `pattern:`, or `policy: no-confidential-rules`). **Fix with the user and re-verify before proceeding.**

### 4. Set up the browser-chat export bridge (optional, one-time manual browser click)

Ask whether the user also wants to export web conversations from `chatgpt.com`, `claude.ai`, `gemini.google.com`, `muse.ai`, or `antigravity.google.com` into Wary Engine. If they decline, record `declined` and skip straight to Step 5.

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
3. **Verify live bridge connectivity and sign-in state** (ask which site(s) the user actually uses and check those via `--site chatgpt|claude|gemini|muse|antigravity`, or omit `--site` only when all three background sites (`chatgpt`, `claude`, and `gemini`) are signed in; `muse` requires a visible foreground tab):
   ```sh
   python tools/chat-export/install_bridge.py status
   python tools/chat-export/cli.py status --site <site>
   ```
   - Exit `0`: bridge connected and target site(s) ready (confirm detected browser).
   - Exit `3`: extension not loaded yet or browser closed; resolve before continuing or explicitly defer.
   - Exit `4`: bridge connected, target site signed out (ask the user to sign in inside their browser; never handle credentials).
4. **Optional recurring daily pulls:** Only after `cli.py status --site <site>` returns `0`, ask whether the user wants a recurring daily incremental pull via their OS scheduler (for example `python tools/chat-export/cli.py bulk --site <site> --dest sources/exports/chat-export-YYYY-MM-DD --incremental --state-file data/runs/chat-export-state.json --update-state`), and reference [`wary-util-chat-export`](../wary-util-chat-export/SKILL.md) for usage and ChatGPT rate-limit rules.

### 5. Preview and admit one clean starter transcript

If the user has named a chat, use it. Otherwise, offer a recent completed human chat from the active harness. Use timestamps and native session metadata to skip the current chat and automated or subagent sessions. Screen the candidate with Step 3. If the user wants a different chat, offer the next one. For the recall demonstration, identify an actual correction or decision in the approved source before choosing the follow-up question. [Supported transcript formats](../../docs/INSTALL-AGENT.md#choose-a-source-adapter-format)

Preview first and confirm the native identity, message count, and SHA-256 with the user before passing `--approve`:

```sh
wary admit --kind <kind> --path "PATH_TO_TRANSCRIPT"
wary admit --kind <kind> --path "PATH_TO_TRANSCRIPT" --approve
wary preflight --details data/walkthrough-preflight.json
```

Preview resolved inference routes and cost/call caps before dispatching model calls:

- **Local or Hosted/BYOM batch extraction:** after authorizing `wary-memory` via `wary setup --authorize-group wary-memory`, run `wary ingest ... --dry-run` with explicit `--profile`, `--provider`, `--group wary-memory`, `--registry data/state/identity`, `--ref <kind>:<id>`, and an approved `--calls` cap and `--dollars` ceiling (use `0` for local-only work; use `--group wary-dev-walkthrough --registry data/state/identity-walkthrough` only for an optional disposable trial; see [Agent installation playbook](../../docs/INSTALL-AGENT.md#ingest-and-read-back) and [OpenAI setup](../../docs/INSTALL-AGENT.md#use-openai-with-a-personal-graph)).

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
2. Run `wary connect --register-hook` (auto-selecting the sole detected client, or passing `--client all` across detected harnesses) to register the loopback read-only MCP endpoint (`http://127.0.0.1:18090/mcp/`), add read-only MCP tool approval entries where supported (`mcp__wary__*` and `mcp__plugin_wary_wary__*` in Claude Code, `default_tools_approval_mode = "auto"` in Codex, `mcpServers.wary.trust = true` in Gemini CLI; pass `--no-trust-mcp` if the user prefers per-call prompts), and merge the client prompt hook cleanly on `claude`, `codex`, and `gemini-cli` without overwriting existing hooks (`cursor`, `windsurf`, and `copilot` register MCP + global skills without a prompt-hook adapter). If a client restricts an agent from editing its own settings file, ask the user to run `wary connect --register-hook` directly in their terminal.
3. **Set up automatic nightly scheduled capture (30-day lookback, daily-capped default):** Preview and, with user approval, authorize the user's native chat folder(s) (`codex=...`, `claude-code=...`) against the authorized `wary-memory` group (`wary setup --authorize-group wary-memory`) with Wary's default 30-day lookback window, 20-source per-run cap, and daily spend/call caps, then register the OS nightly task so memory stays fresh automatically without manual `/wary-capture` runs:
   ```sh
   wary schedule configure --source <kind>=<folder> --registry data/state/identity --profile local --dollars 0 --calls 80 --approve
   wary schedule autostart
   ```
   *(Pass `--group wary-dev-walkthrough --registry data/state/identity-walkthrough` only for a disposable trial, and `--all-history` only if the user explicitly wants to scan older history beyond the default 30-day monthly window.)*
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
Neo4j target / authorized group / registry:
Starter source ref & SHA-256 prefix:
Trial ingest outcome & spend (budget.jsonl):
Recall / quiet control / service-down checks:
Next step: check `wary schedule status` after the first nightly run (or authorize `wary-memory` via `wary setup --authorize-group wary-memory` if you ran a disposable trial; see docs/OPERATOR.md)
```

For promoting to a durable group, refresh, backup/recovery, and source withdrawal after onboarding succeeds, continue with the [Operator guide](../../docs/OPERATOR.md#authorize-a-durable-group).
