# Wary Engine: Agent Installation & Operating Guide

This file is the primary front door when a user hands you this Wary Engine folder or release ZIP on **Windows, macOS, or Linux** and asks you to set it up or operate it. Possession of the package does not authorize reading personal transcripts, installing host software silently, or writing to a live graph without explicit user permission.

## Fast Cross-Platform Setup (Give This Folder to Your Harness)

Follow these steps in order, confirming host installs, screening rules, inference routing, and client config changes with the user:

1. **Try the offline example first (zero setup):**
   ```sh
   python example/run.py
   ```
   *(Use `python3` on macOS/Linux if `python` is absent.)*

2. **Check prerequisites and install missing ones with user authorization:**
   - **Python 3.11+:** required (`python --version` or `python3 --version`).
   - **Neo4j 5.24+ (5.26 LTS recommended) + Java 21:** required for the local personal graph. Download Neo4j Community Server 5.26 LTS from [Neo4j Deployment Center](https://neo4j.com/deployment-center/) or `https://dist.neo4j.org/` (verify its `.sha256` file before extracting):
     - **macOS:** Java 21 (`brew install openjdk@21`) + Neo4j Community 5.26 LTS tarball extracted into `~/Library/Application Support/Wary/vendor/neo4j` (do **not** use unversioned `brew install neo4j`, which installs 2025/2026+ CalVer rather than 5.26 LTS), Neo4j Desktop, or loopback Docker `neo4j:5.26`.
     - **Windows:** Java 21 (`winget install EclipseAdoptium.Temurin.21.JDK`) + Neo4j Community 5.26 ZIP extracted into `%LOCALAPPDATA%\Wary\vendor\neo4j`, Neo4j Desktop, or loopback Docker.
     - **Linux:** Neo4j Community 5.26 package/tarball + Java 21, or loopback Docker.
   - Start and manage the loopback Neo4j Community instance directly with `wary database start --home PATH` (binds loopback `bolt://127.0.0.1:19187`, stores the generated password in Windows Credential Manager on Windows, or OS keychain on macOS/Linux when installed with `[local,keychain]` and private `<WARY_ROOT>/.env` otherwise, writes `NEO4J_*` and `WARY_LOCAL_NEO4J_*` into `.env`, sets the initial password, and waits for Bolt readiness; run `wary database autostart` to register a non-admin, user-scoped sign-in task persisting Neo4j + `wary serve` across reboots).

3. **Install Wary into a dedicated virtual environment:**
   - Recommended user state/venv root: `%LOCALAPPDATA%\Wary` (Windows), `~/Library/Application Support/Wary` (macOS), `~/.local/share/wary` (Linux). An installed wheel defaults to this per-user root automatically from any working directory (set `WARY_STATE_ROOT` only if you want a custom location). Never overwrite an existing managed runtime installation (checked automatically by `wary setup`).
   - Install the prebuilt wheel from PyPI (`wary-engine[local]==1.0.0a53`) or, from an extracted release ZIP, pass the exact bundled wheel path `dist/wary_engine-1.0.0a53-py3-none-any.whl[local]` (avoid `pip install .` or `pip install git+https://...` on a bare GitHub clone during alpha because the prebuilt wheel stages the bundled kit docs, PDFs, and skills; add `,keychain` if you want `keyring` OS credential vault storage):
     ```sh
     python -m venv "<WARY_ROOT>/.venv"
     "<WARY_VENV_PYTHON>" -m pip --disable-pip-version-check install "wary-engine[local]==1.0.0a53"
     # Or from an extracted release ZIP:
     # "<WARY_VENV_PYTHON>" -m pip --disable-pip-version-check install "dist/wary_engine-1.0.0a53-py3-none-any.whl[local]"
     ```
     *(Use `"<WARY_VENV_BIN>/wary"` for the first setup commands below until a new shell picks up the registered `PATH` entry.)*

4. **Inspect the host and initialize state (non-interactive JSON supported):**
   ```sh
   wary setup --status --json
   wary setup --init --install-skills
   ```
   - `wary setup --status --json` detects OS, Python, GPU hardware, Neo4j ports/homes, screening status (rule counts only), installed clients (`codex`, `claude`, `antigravity`, `copilot`, `cursor`, `gemini-cli`, `windsurf`), seat sign-in status (`seat_auth`), and device-aware `recommended_routes`.
   - `--init` initializes `<WARY_ROOT>/config/wary.yaml` (seeded with device- and harness-appropriate `llm.provider` and `role_routes`), `.env`, `data/screen.txt` (created comments-only and fail-closed until the user adds local rules or explicitly confirms no confidential rules), copies durable kit assets (`skills/`, `docs/`, `example/`, `tools/chat-export/`, `screen/`, `README.md`, `AGENTS.md`, `Wary-Quick-Reference.pdf`, `Wary-Security-Guide.pdf`, `LICENSE`, `NOTICE`, `config/wary.yaml.example`) into `<WARY_ROOT>/kit/`, writes `<WARY_ROOT>/bin/wary` (`wary.cmd` on Windows), and registers `<WARY_ROOT>/bin` on your user `PATH` by default (pass `--no-path` to opt out). If your agent runs inside a restricted sandbox that blocks writing user `PATH` (for example Windows `HKCU\Environment\Path`), `wary setup --init` exits non-zero with a clear `stderr` error so you can re-run `--init` outside the sandbox (it is idempotent). Because the wheel bundles those kit assets directly, `wary setup --init --install-skills` works from any working directory without `--kit-root`.
   - `--install-skills` stages all seven global skills (`wary-traverse`, `wary-loose-ends`, `wary-reorient`, `wary-capture`, `wary-case-study-flag`, `wary-util-onboard`, `wary-util-chat-export`) in durable `<WARY_ROOT>/kit/skills/` with hash-tracked upgrades and automatic cleanup of unmodified retired skill links (so deleting the extracted ZIP folder never breaks skills, and future releases upgrade cleanly). It always creates and populates `~/.agents/skills/` (the shared cross-client skills directory, loaded directly by Copilot, Cursor, and Gemini CLI) and links native skill directories where required (`~/.codex/skills/` for Codex, `~/.gemini/config/skills/` for Antigravity unless already linked to `~/.agents/skills/`, `~/.codeium/windsurf/skills/` for Windsurf, and `~/.claude/skills/` for Claude Code when the `wary@wary` plugin is not enabled). When Claude Code has the `wary@wary` plugin enabled (installed by `wary connect`), Claude Code loads the skills through the plugin instead and Wary removes Wary-managed standalone copies from `~/.claude/skills/` only (preserving `~/.agents/skills/` and any user-customized copies). If exactly **one** client is detected, `--install-skills` selects it automatically; pass `--client all` on multi-client machines or `--client <name>` to target one harness.
   - Direct the user to run `wary setup --secrets` in their own local terminal whenever they want to store or rotate `NEO4J_PASSWORD` or API keys in Windows Credential Manager / OS keychain (never paste secrets into AI chat).

5. **Choose the inference & embedding route (device-aware, zero API keys preferred):**
   - **Suitable GPU detected (`gpu_local` / `gpu_detected_using_seat`):** run a local OpenAI-compatible GPU server (`llama-server`, Ollama, or LM Studio) on loopback (for example `:18082`, Ollama `:11434`, or LM Studio `:1234`) and set `WARY_LOCAL_LLM_URL`, `WARY_LOCAL_LLM_MODEL`, and (if your server requires `--api-key`) `WARY_LOCAL_LLM_API_KEY`. Pair with a local `llama-server` Nomic embedding endpoint (`:18081`) or run `wary setup --download-cpu-onnx` to use in-process CPU ONNX embeddings without running a second embedding server. If a capable GPU (such as Apple Silicon) is detected with no local LLM server listening yet and a signed-in Claude/Codex harness is present, `wary setup --init` defaults to that `$0` signed-in harness + CPU ONNX so Wary works immediately out of the box until you start a local GPU runtime.
   - **No suitable GPU detected (`cpu_onnx_fallback`):** offer the in-process CPU ONNX Nomic embedder + MiniLM reranker (`wary setup --download-cpu-onnx`, with user approval) so the user needs **no API key and no separate `llama-server` daemon**. `wary setup --init` automatically selects the right `$0` signed-in harness route for the machine:
     - **Claude Code + Codex:** `codex-seat` (`gpt-5.4-mini`) for nightly extraction + `claude-seat` (`haiku`) for fast turn-time hook judging.
     - **Claude Code only:** `claude-seat` (`sonnet` extraction + `haiku` hook judging).
     - **Codex only:** `codex-seat` (`gpt-5.4-mini`) for both extraction and judging.
   - **Hosted API / BYOM:** configure `config/wary.yaml` with an approved endpoint-scoped credential and explicit `--dollars` / `--calls` caps.

6. **Confirm local confidential screening (relay, never collect in chat), configure nightly scheduled capture, and start the read-only reader:**
   - **Never ask the user to type confidential client names into an AI chat.** Check `screen_policy` and `screen_rules_count` in `wary setup --status --json` and direct the user to run `wary setup --screen` in their own local terminal (or edit `<WARY_ROOT>/data/screen.txt` directly) to add private client/project names or explicitly confirm no confidential screening rules are needed (`policy: no-confidential-rules`).
   - `python -m wary.intake.scrub check`, `wary admit --approve`, `wary ingest`, `wary schedule configure --approve`, `wary schedule run`, and `wary exchange` fail closed when zero active screening rules are loaded and no explicit `policy: no-confidential-rules` confirmation is present (manual commands also accept `--no-screen-rules`, recorded in receipts).
   - **Enable automatic nightly capture (30-day lookback, daily-capped default):** Preview and, with user approval, authorize the user's native chat folder(s) reusing the verified identity registry (`wary schedule configure --source <kind>=<folder> --registry data/state/identity-walkthrough --profile local --dollars 0 --calls 80 --approve`, which defaults to a 30-day lookback and 20 sources per run under daily spend/call caps), then run `wary schedule autostart` so Wary captures new conversations every night automatically. (`wary-capture` / `wary ingest-live` remains available as an optional immediate-save shortcut when the user does not want to wait for the nightly run.)
   - On a fresh empty local database, once you have chosen embeddings (`wary setup --download-cpu-onnx` or a loopback embedding server), establish the local embedding space with `wary database init-embeddings` (refuses any populated or incompatible database while keeping `wary serve` strictly read-only).
   - For managed Neo4j, register sign-in autostart with `wary database autostart` (so Neo4j `:19187` and the loopback read-only MCP server `:18090` survive reboots) **and** start the reader in the current session with `wary serve --config <WARY_ROOT>/config/wary.yaml --transport http --host 127.0.0.1 --port 18090` (reads `graphiti.group_id` from `config/wary.yaml`) so `wary connect` verifies `reader=reachable` immediately. For external Docker or Neo4j Desktop databases, run `wary serve` directly instead of `wary database autostart`.

7. **Connect the read-only MCP server and recall hook:**
   ```sh
   wary connect --register-hook
   ```
   - Pass `--client all` on multi-client machines (covering detected `claude`, `codex`, `gemini-cli`, `cursor`, `windsurf`, `copilot`, and `antigravity`). Wary's MCP server is strictly loopback and read-only (`readOnlyHint=True` on every tool, zero write tools). `wary connect --register-hook` registers the loopback MCP endpoint (including automated `cursor`, `windsurf`, and `copilot` VS Code/CLI MCP configs as well as `claude`, `codex`, `gemini-cli`, `antigravity`, and `claude-desktop`), enables read-only auto-approval trust where supported (`mcp__wary__*` and `mcp__plugin_wary_wary__*` in Claude Code `settings.json`, `default_tools_approval_mode = "auto"` in Codex `config.toml`, `mcpServers.wary.trust = true` in Gemini CLI `settings.json`; pass `--no-trust-mcp` to opt out), registers the turn-time recall hook on clients with a Wary prompt-hook adapter (`claude`, `codex`, and `gemini-cli` via `BeforeAgent` running `wary hook gemini-cli`; `cursor`, `windsurf`, and `copilot` use MCP + global skills, and `antigravity` uses `wary hook antigravity`), and enables turn-time recall by default on fresh installs (preserving any existing `wary hook off` setting). For Claude Code, `wary connect` also stages and updates the versioned native Claude Code plugin bundle under `<WARY_ROOT>/claude-plugin/` (bundling the seven global skills, optional prompt hook, and `.mcp.json`).
   - **Claude Code auto-mode permission note:** Because `wary connect` writes MCP allow rules into `~/.claude/settings.json`, Claude Code's auto-mode classifier may block an agent from executing it directly. Have the human operator run `wary connect --register-hook` themselves or explicitly approve that single command by name; never attempt to route around the permission classifier.
   - **Upgrading an existing install (Windows lock + `wary` -> `wary-engine` package migration):** Before upgrading in place, stop any running `wary serve` process (including one started by `wary database autostart`) so Windows does not fail with `WinError 32` on a locked `.venv\Scripts\wary.exe`. Because `alpha.48+` ships under distribution name `wary-engine` (`wary_engine-1.0.0a53-py3-none-any.whl`) while keeping `import wary` and the `wary` CLI unchanged, uninstall any older `wary` distribution from `<WARY_ROOT>/.venv` **first** (`python -m pip uninstall -y wary`; if both were accidentally installed, uninstall both `wary` and `wary-engine`), then run `python -m pip install --upgrade "wary-engine[local]==1.0.0a53"` (or `"dist/wary_engine-1.0.0a53-py3-none-any.whl[local]"` from a release ZIP), confirm `wary --version` prints `wary 1.0.0a53`, run `wary setup --install-skills` and `wary connect --register-hook`, and restart `wary serve`. Existing `<WARY_ROOT>/data/screen.txt` files are preserved untouched.
   - Verify live recall on one fresh chat and a quiet control on an unrelated question. Note: running `wary schedule audit` from an active chat normally flags that open transcript as `source_unreadable_or_changing` with exit code `2`; treat that as expected for a live chat, not an install error.

## Documentation Map

- [End-User Quick Reference (PDF)](Wary-Quick-Reference.pdf): printable one-page overview of daily habits, BYOM routes, and privacy guardrails.
- [Security & Scrubbing Architecture (PDF)](Wary-Security-Guide.pdf): one-page IT, Legal, and Compliance overview of the 4-stage Scrub pipeline, deterministic security controls, and data-egress boundaries.
- [README](README.md): overview, offline example, release version, and quickstart.
- [Install overview](docs/INSTALL.md) · [Agent playbook](docs/INSTALL-AGENT.md) · [Human walkthrough](docs/INSTALL-HUMAN.md)
- [Founding principles](docs/PRINCIPLES.md) · [Architecture](docs/ARCHITECTURE.md) · [Operator guide](docs/OPERATOR.md)
- [Record contract](docs/RECORD-CONTRACT.md) · [Coverage checks](docs/COVERAGE.md) · [Memory exchange](docs/EXCHANGE.md)
- [Browser chat exporter](tools/chat-export/README.md) · [Bundled onboarding skill](skills/wary-util-onboard/SKILL.md) · [Live capture skill](skills/wary-capture/SKILL.md)
- Repo-scoped developer extensibility skills (in source checkouts / extracted ZIP): `.agents/skills/wary-util-add-lens/SKILL.md`, `.agents/skills/wary-util-add-ide/SKILL.md`, `.agents/skills/wary-util-add-mcp-tool/SKILL.md`.

## Non-Negotiable Boundaries

- **Human approval gates stay human:** never admit personal sources, download models, install system binaries, send data to cloud APIs, or touch a durable group without explicit user confirmation.
- **Never bear false witness:** deterministic code verifies and slices verbatim source quotes; model summaries stay distinct from raw bytes.
- **Ship only what exists:** inspect actual files and command output rather than assuming behavior.
