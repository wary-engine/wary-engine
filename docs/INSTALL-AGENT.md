# Install Wary Engine with an agent

Use this playbook and command reference when setting up Wary Engine on the user's own computer. Run setup steps under the host client's normal confirmation flow, and confirm explicitly on user choices such as confidential screening rules, cloud/API spend authorization, or IT restrictions.

> **Browser-chat stop sign:** If you are in a plain web browser tab or mobile app (`gemini.google.com`, `chatgpt.com`, `claude.ai`) without local shell access, **stop here**. Do not print commands, Python/venv steps, database details, or architecture. Explain plainly that Wary runs privately on the user's computer, link **only** the matching desktop app (Gemini: `https://antigravity.google/download`, Claude: `https://claude.ai/download` Code tab, ChatGPT: `https://chatgpt.com/download` Codex mode), and ask them to paste `Read https://waryengine.com/install.md and help me install Wary Engine.` there.

## Establish the destination

1. Run `wary setup --status --json` to inspect OS, Python, GPU hardware, Neo4j ports/homes, Java home, configured group authorization (`configured_group`, `durable_group_authorized`), detected clients, and seat sign-in status (`seat_auth`) without modifying state. Start with a local loopback database (`wary database start --home PATH` for Neo4j Community 5.24+, which configures loopback-only Neo4j, auto-detects portable Java 21 ZIPs extracted into `<WARY_ROOT>/vendor/jdk` when `winget`/admin is unavailable, and auto-generates a strong random `NEO4J_PASSWORD` straight into Windows Credential Manager / macOS Keychain as the recommended default). With explicit user approval after confirming `owner.name` and `owner.slug`, authorize the default `wary-memory` group via `wary setup --authorize-group wary-memory` and use `data/state/identity` (use a disposable `wary-dev-*` group such as `wary-dev-walkthrough` and `data/state/identity-walkthrough` only if the user explicitly requests a throwaway trial or is testing against an existing production database). Whenever the operator wants to supply an existing standalone Neo4j password, choose a custom password, or store an API key, launch `wary setup --secrets --window --key <NAME>` so a dedicated local terminal window pops up for a single paste/entry straight into Credential Manager / OS Keychain (never write passwords or API keys into `.env` or ask for them in chat).
2. Check the GPU, installed runtimes, available model IDs (`local_llm_runtime.discovered_servers`; pass `--probe-local` on no-GPU hosts when checking a CPU/external loopback server), and responding loopback endpoints (`:18082`, Ollama `:11434`, LM Studio `:1234`, `llama-server` `:8080`). When a responding local LLM server is discovered, `wary setup --init` automatically seeds `llm.providers.local.api_url` and `model` into `config/wary.yaml`. If a suitable GPU is present, recommend local GPU models (`llama-server`, Ollama, or LM Studio) or BYOM first. If no suitable GPU is present, offer the in-process CPU ONNX Nomic fallback (`wary setup --download-cpu-onnx`, explicit user opt-in) paired with signed-in `claude-seat` or `codex-seat` (auto-selected by `wary setup --init`), or an authorized API provider. [Hardware discovery](../skills/wary-util-onboard/SKILL.md) · [Platform install commands](#install-python-packages)
3. Keep the existing graph's embedding space. Record the selected provider and exact model for each role, fixture results, elapsed time and usage in the provider's billing units. Mark unavailable costs as unknown. Preserve existing working settings and obtain authorization before enabling a new destination. [Configure Neo4j and identity](#configure-identity-secrets-and-routing) · [Account setup](#extract-with-a-signed-in-codex-or-claude-account)

## Screen and admit one source

Suggest a recent completed human chat using session metadata, or use the chat the operator names. Skip the current chat and automated sessions. Explain that Scrub checks raw content and the path for confidential terms before model extraction. Check `screen_policy` and `screen_rules_count` via `wary setup --status --json`. If screening is not configured yet, guide the operator right in chat (do not pop up a terminal by default): give concrete examples of what to enter (client/project names, matter/ticket code formats, domains, or "none" for personal installs), convert their plain-English input into validated `name:` / `pattern:` regex entries, and show the full rule block back with a plain-English explainer (example hits and what each rule avoids) before locking it into `data/screen.txt`. Mention once that strict NDA literal names can stay out of cloud chat (author regexes from a fake format example and let them paste private `name:` lines directly into `data/screen.txt` or optional `wary setup --screen`). Screening starts comments-only and fails closed with zero active rules unless configured or the operator explicitly passes `--no-screen-rules` on manual commands (recorded in receipts). A screen file contains `name:`, `pattern:`, or `policy: no-confidential-rules` entries. Set `WARY_SCRUB_PATH` to choose a different file.

Run the screen and the metadata-only admission preview. Stop on a configuration error, unexpected match or identity mismatch. Show the native ID, source kind, message count and SHA-256 before using `--approve`. Admission covers those exact bytes. Sending them to a hosted provider requires the operator's authorization for that destination. [Adapters and admission](#choose-a-source-adapter-format)

## Ingest and read back

Run the documented one-source dry run using the exact `ref` from admission. Check extraction, identity, embedding and ranking destinations, seat sign-in readiness (`seat_status`, verified automatically on `--dry-run` for `claude-seat` and `codex-seat`), the graph target, and the call and dollar ceilings. For a fully local model run use `--dollars 0`. Proceed once the operator has authorized that route and budget. Pause on an uncertain charge, a held source or an unexpected destination. [OpenAI ingest command](#use-openai-with-a-personal-graph) · [Local ingest settings](#configure-local-inference)

Check the run's status, budget, review queue and graph indexes. Start the loopback reader, check its group with MCP `get_status`, and follow a returned claim to the original episode. Distinguish automated acceptance from human review. [Projection checks](#extract-and-verify-one-source)

## Keep sessions current

After the first source verifies the route, configure [scheduled ingestion](OPERATOR.md#scheduled-session-ingestion). Show the operator the source folders, any browser accounts/sites to export, graph destination, model route, default monthly lookback window (`--lookback-days 30`, or `--since YYYY-MM-DD`, or explicit `--all-history`), per-run cap (`--max-sources 20`), and daily ingestion allowance. `wary schedule configure` previews the policy; `--approve` records standing permission to capture future versions of sessions in those folders. All recurring inventories on one local calendar date share its allowance. Pending work resumes on later dates with saved artifacts, spending and uncertain reservations retained. Individual withdrawals remain effective. This approval is separate from trusting the recall hook.

Use `wary schedule configure`, `wary schedule autostart` (registers the daily OS task via `conhost.exe --headless` on Windows, `launchd` on macOS, or `systemd` user timer on Linux), `wary schedule run --dry-run`, `wary schedule status`, and `wary schedule audit` across Windows, macOS, and Linux. Configure the bundled browser bridge and load its extension before enabling browser pulls. Keep normal and private account selections distinct (`--browser-site` and `--private-browser-site`), with independent account-bound checkpoints. Do not treat private sign-in as permanent or silently select the normal account. Run `wary schedule run --dry-run`, inspect the result, then verify one authorized live run and its source readback. A task registration alone does not prove overnight capture succeeded. Use `wary schedule status` after the scheduled run and report failures or pending work. If you run `wary schedule audit` from an active chat session, that open transcript is still being written and will normally report `source_unreadable_or_changing` with exit code `2`; treat that as expected for the live chat rather than an install or audit error.

## Verify a fresh chat

Run `wary connect --register-hook` (auto-selecting the sole detected client, or passing `--client all` across detected harnesses such as Claude Code, Codex, Gemini CLI, Cursor, Windsurf, Copilot, and Antigravity) to register the loopback read-only MCP server, enable read-only MCP auto-approval trust where supported (`mcp__wary__*` and `mcp__plugin_wary_wary__*` in Claude Code, `default_tools_approval_mode = "auto"` in Codex, `mcpServers.wary.trust = true` in Gemini CLI), stage/update the native Claude plugin (and remove Wary-managed standalone duplicates in `~/.claude/skills/` so skills load once), and register the turn-time recall hook on clients with a Wary prompt-hook adapter (`claude`, `codex`, `gemini-cli`; `cursor`, `windsurf`, and `copilot` use MCP + global skills, and `antigravity` uses `wary hook antigravity`), enabling all-chat turn-time recall by default on fresh installs (run `wary hook on` on upgraded installs that previously ran `wary hook off` or `arm`). Wary's MCP tools are strictly loopback and read-only (`readOnlyHint=True`), so `wary connect` adds read-only MCP tool approval entries by default (pass `--no-trust-mcp` if the operator prefers per-call prompts). If a client restricts an agent from editing its own settings file, ask the operator to run `wary connect --register-hook` directly in their terminal. For a hosted selector, explain that current and recent chat text and candidate memories can reach the provider. Configure the shared reader and hook allowance when a spending limit applies. [Client setup](#other-clients) · [Recall budget](OPERATOR.md#share-an-api-budget-with-the-reader)

- **Relevant recall:** with recall enabled (`wary hook on`, or `wary hook arm 1` for a single isolated test chat), ask a fresh chat about the chosen prior decision without supplying the answer. Compare the actual reply, hook receipt, and original episode (optionally comparing against a baseline chat with `wary hook off`).
- **Quiet control:** in another fresh chat, ask a genuinely unrelated question. Its receipt should report `no-match`, zero records, and zero source conversations.
- **Outage check (disposable stack):** stop the reader, send a prompt in a fresh chat, and verify its receipt reports the outage without blocking the chat. Restore the reader, confirm an evidence read, and leave the hook in the user's chosen state (`wary hook on` for everyday recall, or `wary hook off` if they prefer it paused).

Report what ran, what the user saw, the source and destination, costs, and anything still unverified. Changing a durable graph, withdrawing a source or applying reviewed changes requires separate authorization. [Operator guide](OPERATOR.md)

---

## Command Reference (For Local Agents)

The sections below supply exact cross-platform commands and templates for the local agent to execute directly (or for technical operators inspecting the setup). [Versions and prereleases](VERSIONING.md)

### Install Python packages

Install the prebuilt wheel from PyPI (`wary-engine[local]==1.0.1`) or from `dist/` inside the extracted release ZIP into a dedicated virtual environment under `<WARY_ROOT>` (`%LOCALAPPDATA%\Wary` on Windows, `~/Library/Application Support/Wary` on macOS, `~/.local/share/wary` on Linux):

```powershell
py -3 -m venv "$env:LOCALAPPDATA\Wary\.venv"
& "$env:LOCALAPPDATA\Wary\.venv\Scripts\python.exe" -m pip --disable-pip-version-check install "wary-engine[local]==1.0.1"
# Or from an extracted release ZIP: ... install "dist\wary_engine-1.0.1-py3-none-any.whl[local]"
& "$env:LOCALAPPDATA\Wary\.venv\Scripts\wary.exe" setup --init --install-skills
```

```sh
python3 -m venv "$HOME/.local/share/wary/.venv"   # macOS: "$HOME/Library/Application Support/Wary/.venv"
"$HOME/.local/share/wary/.venv/bin/python" -m pip --disable-pip-version-check install "wary-engine[local]==1.0.1"
# Or from an extracted release ZIP: ... install "dist/wary_engine-1.0.1-py3-none-any.whl[local]"
"$HOME/.local/share/wary/.venv/bin/wary" setup --init --install-skills
```

When `WARY_STATE_ROOT` is unset, an installed wheel defaults its home to `<WARY_ROOT>` from any working directory, installs a `wary` CLI shim on user `PATH` by default (`--no-path` to opt out), copies durable kit assets into `<WARY_ROOT>/kit/`, and creates a comments-only `data/screen.txt` template (fail-closed until configured). `--install-skills` populates `~/.agents/skills/` (used directly by Copilot, Cursor, and Gemini CLI) and links native skill directories (`~/.codex/skills/`, Antigravity `~/.gemini/config/skills/` unless already linked to `~/.agents/skills/`, `~/.codeium/windsurf/skills/`, and `~/.claude/skills/` when the `wary@wary` plugin is not enabled). On Linux, add `,keychain` inside `[local]` for `keyring` OS keychain storage. Omit `[local]` only to skip local ONNX embeddings and MiniLM reranking. Confirm clean state with `wary --version`, `wary example`, and `wary preflight --status`.

From a contributor Git checkout (without `dist/`), run `python -m pip install -e ".[local]"` inside `.venv` and print the bundled template path anytime with:

```sh
python -c "from importlib.resources import files; print(files('wary').joinpath('config','wary.yaml.example'))"
```

### Configure identity, secrets, and routing

`config/wary.yaml` holds non-secret provider, owner and server settings. Give `owner.slug` a stable value before ingest. Store passwords and API keys in Windows Credential Manager, macOS Keychain, or Linux OS Keychain (`[local,keychain]`) using `wary setup --secrets --window --key NEO4J_PASSWORD` (strips any stale plaintext copy from `.env`). Never write passwords or API keys into plaintext `.env` files. Relative `--run` and `--registry` paths resolve under `<WARY_ROOT>` automatically. `WARY_CONFIG` selects a particular YAML file and `WARY_ENV_FILE` selects a particular dotenv file.

### Create the disposable Neo4j target

For a managed loopback Neo4j Community 5.24+ installation (recommended), download **Neo4j Community Server 5.26 LTS** from [Neo4j Deployment Center](https://neo4j.com/deployment-center/) or `https://dist.neo4j.org/` (verify its `.sha256` checksum; on Windows where `winget` or admin rights are blocked, download the official **Adoptium Temurin 21 portable ZIP** from `https://adoptium.net/temurin/releases/?version=21` and extract it into `%LOCALAPPDATA%\Wary\vendor\jdk`, which `wary database start` and `autostart` detect automatically without system `PATH` edits, or pass `--java-home PATH`; on macOS, install Java 21 via `brew install openjdk@21` and extract the 5.26 LTS tarball rather than running unversioned `brew install neo4j`, which installs 2025/2026+ CalVer), extract Neo4j into `<WARY_ROOT>/vendor/neo4j`, and run:

```sh
wary database start --home "PATH_TO_NEO4J_COMMUNITY"
```

That initializes loopback-only `neo4j.conf` on Bolt port `19187`, auto-generates a strong random `NEO4J_PASSWORD` straight into Windows Credential Manager, macOS Keychain, or Linux OS Keychain (`[keychain]`), writes only non-secret `NEO4J_*` and `WARY_LOCAL_NEO4J_*` connection settings into `.env`, sets the initial password, and waits for Bolt readiness. Run `wary database autostart` to register a non-admin, battery-safe sign-in task for Neo4j and `wary serve`, and `wary database stop` to shut it down cleanly.

For an external Neo4j Desktop or standalone Community Server bound to loopback, verify `RETURN 1`, store non-secret connection values in `.env` (port `19187` for `wary database start`, or `7687` for standalone Neo4j on the default Bolt port), and store the password in the OS credential vault via `wary setup --secrets --window --key NEO4J_PASSWORD`:

```dotenv
NEO4J_URI=bolt://127.0.0.1:19187
NEO4J_DATABASE=neo4j
NEO4J_USER=neo4j
GRAPHITI_GROUP_ID=wary-memory
```

If using Docker instead, set `NEO4J_AUTH` privately in the launching shell and publish only loopback ports:

```sh
docker run --name wary-walkthrough -p 127.0.0.1:19187:7687 -p 127.0.0.1:19474:7474 --env NEO4J_AUTH neo4j:5.26
```

### Troubleshooting Windows Java startup through Codex

A Java process started through Codex on Windows can fail while initializing a Java NIO selector with `Unable to establish loopback connection` (with `UnixDomainSockets` / `Invalid argument: connect`, [Codex issue #40902](https://github.com/openai/codex/issues/40902)). Retry with a temporary socket-directory override (`-Djdk.net.unixdomain.tmpdir=Z:/wary-nonexistent-socket-dir` in `JAVA_TOOL_OPTIONS` or before the main class / `-jar` on that one command), or run the step in an ordinary PowerShell window.

### Choose a source-adapter format

- `codex`: Native Codex rollout JSONL (`--ref codex:<relative-log-path>` required if copied outside `~/.codex/sessions`)
- `claude-code`: Native Claude Code transcript `<session-uuid>.jsonl`
- `antigravity`: Native Antigravity `transcript_full.jsonl` (refuses subagents and headless extractors; pass `--ref antigravity:<uuid>` if no UUID appears in path)
- `chat-export`: Normalized flat JSON (`chatgpt-native:<id>`, `claude-web:<id>`, `gemini-web:<id>`, `muse-web:<id>`, `grok-web:<id>`, or `antigravity-remote:<id>`). The bundled browser bridge in [tools/chat-export/README.md](../tools/chat-export/README.md) automates ChatGPT, Claude, Gemini, Muse, and Antigravity Remote; `grok-web:<id>` is accepted for Grok flat JSON exports matching the shared schema.
- `chatgpt-export`: Official OpenAI `Settings -> Data Controls` `conversations.json` (single conversation or multi-chat with `--conversation-id <id>`, ref `chatgpt-export:<id>`)
- `claude-export`: Official Anthropic `Settings -> Export Data` `conversations.json` (single conversation or multi-chat with `--conversation-id <uuid>`, ref `claude-export:<uuid>`)
- `gemini-cli`: Gemini CLI `~/.gemini/tmp/*/chats/session-*.json` (ref `gemini-cli:<session-id>`)

Screen and preview admission before approving exact bytes:

```sh
python -m wary.intake.scrub check "PATH_TO_TRANSCRIPT"
wary admit --kind codex --path "PATH_TO_TRANSCRIPT"
```

### Use OpenAI with a personal graph

Set `llm.provider` and `embedder.provider` to `openai` in private `config/wary.yaml`, store `OPENAI_API_KEY` via `wary setup --secrets --window --key OPENAI_API_KEY` (never in `.env`), authorize `wary-memory` via `wary setup --authorize-group wary-memory` (or pass `--group wary-dev-walkthrough --registry data/state/identity-walkthrough` for a disposable trial), and preview a bounded ingest (replace `SOURCE_REF` with the admission ref):

```sh
wary ingest --profile api --provider openai --run data/runs/walkthrough --group wary-memory --selection personal --ref SOURCE_REF --registry data/state/identity --neo4j-uri bolt://127.0.0.1:19187 --neo4j-database neo4j --dollars 0.80 --calls 40 --dry-run
```

For a custom hosted endpoint (such as xAI / Grok at `https://api.x.ai/v1` with `XAI_API_KEY`, or OpenRouter / LiteLLM), configure its HTTPS URL, model names, dimensions, rates and endpoint-specific `api_key_env` in the provider blocks. Use a fresh database and registry when changing embedding spaces. [Configuration example](../config/wary.yaml.example)

### Configure local inference

Keep both provider choices at `local` with the `[local]` extra installed:

- **With a suitable GPU (recommended):** start a loopback OpenAI-compatible chat runtime (`:18082`, Ollama `:11434`, LM Studio `:1234`, or `llama-server` `:8080`). `wary setup --status` (add `--probe-local` on no-GPU machines) discovers responding servers and models, and `wary setup --init` seeds `llm.providers.local.api_url` and `model` automatically (or override via `WARY_LOCAL_LLM_URL`, `WARY_LOCAL_LLM_MODEL`, and `WARY_LOCAL_LLM_API_KEY`). Pair with a loopback `llama-server` Nomic embedding server on `:18081` (`768` dims + `POST /tokenize`) plus MiniLM ONNX, or run `wary setup --download-cpu-onnx`.
- **Without a suitable GPU (CPU ONNX fallback):** run `wary setup --download-cpu-onnx` to install `nomic-embed-text-v1.5` and `ms-marco-MiniLM-L6-v2` into `<state>/models/` and enable `embedder.local.backend: onnx` (`WARY_LOCAL_EMBEDDING_BACKEND=onnx`, `WARY_EMBEDDER_DIR`).
- **Initialize a fresh empty local database before starting `wary serve`:** run `wary database init-embeddings` on a verified-empty database to build Graphiti indexes and write `embedding-profile.json` (skip on `--profile api` OpenAI databases).

```dotenv
WARY_LOCAL_SOURCES=personal
WARY_LOCAL_NEO4J_URI=bolt://127.0.0.1:19187
WARY_LOCAL_NEO4J_DATABASE=neo4j
WARY_LOCAL_ALLOW_EMPTY_REBUILD=1
WARY_LOCAL_LLM_URL=http://127.0.0.1:18082
WARY_LOCAL_LLM_MODEL=YOUR_LOCAL_MODEL_ALIAS
WARY_LOCAL_LLM_API_KEY=local-loopback
WARY_LOCAL_EMBEDDING_URL=http://127.0.0.1:18081
WARY_RERANKER_DIR=ABSOLUTE_PATH_TO_MINILM_DIR
```

Run ingest with `--profile local --provider local --dollars 0`, and remove `WARY_LOCAL_ALLOW_EMPTY_REBUILD=1` after the initial write. To use the local model for turn-time selection, set `"judge": true` in `data/state/memory/settings.json`.

### Extract with a signed-in Codex or Claude account

Configure local embeddings (`:18081` or `wary setup --download-cpu-onnx`) and MiniLM, authorize `wary-memory` via `wary setup --authorize-group wary-memory`, verify `codex login status` (`codex-seat`) or `claude auth status` (`claude-seat`), and preview a zero-API-spend ingest:

```sh
wary ingest --profile local --provider codex-seat --selection personal --ref SOURCE_REF --run data/runs/walkthrough --registry data/state/identity --group wary-memory --neo4j-uri bolt://127.0.0.1:19187 --neo4j-database neo4j --dollars 0 --calls 40 --dry-run
```

Swap `--provider claude-seat` on Claude-only machines. If the CLI rejects the model, set `llm.providers.codex-seat.model` or `llm.providers.claude-seat.model` in `config/wary.yaml` and preview again. (For optional immediate capture without waiting for nightly runs, see [`wary-capture`](../skills/wary-capture/SKILL.md) / `wary ingest-live`.)

### Extract and verify one source

After user approval, repeat the dry-run ingest command without `--dry-run` (pass `--manual-review` to pause governing/principles layers for human edits). Run `wary preflight --status --run data/runs/walkthrough`, confirm Neo4j `SHOW INDEXES` reports indexes online, start `wary serve --config config/wary.yaml --transport http --host 127.0.0.1 --port 18090`, check `http://127.0.0.1:18090/health`, and run `wary connect --register-hook`.

### Compare the first replies on your own decision

For a direct A/B check, ask the same question in two fresh chats with the same model and tool access: first with `wary hook off`, then with `wary hook on` (or `wary hook forget` followed by `wary hook arm 1` for a single isolated chat). Open the receipt link to verify verbatim source quotes against the original episode, and optionally log a turn verdict via `wary hook feedback SESSION TIMESTAMP helped|none-helped|no-memory`.

### Other clients

- **Codex:** `wary connect --client codex --register-hook` (or manual `codex mcp add wary --url http://127.0.0.1:18090/mcp/`, `hooks = true` under `[features]` in `config.toml`, and `UserPromptSubmit` running `"<WARY_VENV_BIN>/wary" hook codex` in `hooks.json`).
- **Claude Code:** Run `wary connect --client claude --register-hook` (if the client restricts editing `~/.claude/settings.json`, have the user run that command directly in their terminal). Stages the native `wary@wary` plugin, adds read-only MCP tool approval entries (`mcp__wary__*`, `mcp__plugin_wary_wary__*`; pass `--no-trust-mcp` to opt out), and enables turn-time recall on fresh installs.
- **Gemini CLI:** Run `wary connect --client gemini-cli --register-hook` (`mcpServers.wary` + `BeforeAgent` hook in `~/.gemini/settings.json`) and `wary setup --install-skills --client gemini-cli` (`~/.agents/skills/`).
- **Cursor:** Run `wary connect --client cursor` (`~/.cursor/mcp.json`) and `wary setup --install-skills --client cursor` (`~/.agents/skills/`). Uses MCP + skills.
- **Windsurf:** Run `wary connect --client windsurf` (`~/.codeium/windsurf/mcp_config.json`) and `wary setup --install-skills --client windsurf` (`~/.codeium/windsurf/skills/`). Uses MCP + skills.
- **GitHub Copilot Chat in local VS Code:** Run `wary connect --client copilot` (VS Code User `mcp.json` + `~/.copilot/mcp-config.json`) and `wary setup --install-skills --client copilot` (`~/.agents/skills/`). Uses MCP + skills.
- **Antigravity:** Run `wary connect --client antigravity` (or add `http://127.0.0.1:18090/mcp/` under `mcpServers.wary` in `~/.gemini/config/mcp_config.json`), run `wary setup --install-skills --client antigravity` (links `~/.gemini/config/skills/` unless already linked to `~/.agents/skills/`), and register `SessionStart` and `PreInvocation` command hooks in `~/.gemini/config/hooks.json` running `"<path-to-venv-python>" -m wary hook antigravity` (timeout `120`).

### Upgrading Wary in place

On Windows, stop any running `wary serve` process (including `Wary Services` autostart) before upgrading so Windows does not fail with `WinError 32` on `.venv\Scripts\wary.exe`:

1. Stop `wary serve` before running `pip`. On Windows, run `Stop-ScheduledTask -TaskName "Wary Services"` (if autostart is enabled) **and** confirm no `wary.exe` / `wary serve` process remains running (builds before `alpha.56` leave the reader alive after `Stop-ScheduledTask`). On macOS/Linux, unload or stop the user service (`launchctl bootout "gui/$(id -u)/dev.wary.services"` / `systemctl --user stop wary-services.service`) or stop any manually started `wary serve`.
2. **Upgrading from `alpha.47` or earlier (`wary` -> `wary-engine` migration):** run `python -m pip uninstall -y wary` first (if both were installed, uninstall both `wary` and `wary-engine`). `<WARY_ROOT>/data/` (including `data/screen.txt`) stays untouched.
3. Install the new wheel inside `.venv`: `python -m pip install --upgrade "wary-engine[local]==1.0.1"` (or `"dist/wary_engine-1.0.1-py3-none-any.whl[local]"`) and verify `wary --version` prints `wary 1.0.1`. If an interrupted upgrade left `~ary*` directories in `site-packages`, delete them and run `python -m pip install --force-reinstall --no-deps "wary-engine==1.0.1"`.
4. Run `wary setup --install-skills` and `wary connect --register-hook` (pass `--client all` on multi-client machines; Antigravity: `wary connect --client antigravity`) to refresh global skills, update Claude Code's plugin cache, and surface any stale-config warnings.
5. Restart services: run `wary database autostart` (refreshes the launcher) and on Windows `Start-ScheduledTask -TaskName "Wary Services"` (or restart `wary serve` directly for external Neo4j). Skip `wary database init-embeddings`, screening setup, and `wary database start --home` on an existing installation.

Run `wary --help` for the command list. [Daily operation](OPERATOR.md) · [Record contracts](RECORD-CONTRACT.md)
