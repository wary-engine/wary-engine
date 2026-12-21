# Install Wary Engine

This guide covers installing Wary Engine on Windows, macOS, or Linux from PyPI (`wary-engine[local]==1.0.0a55`) or the release ZIP (`dist/wary_engine-1.0.0a55-py3-none-any.whl`). Start with the offline example (`wary example` or `python example/run.py`), then set up one approved conversation, a disposable local graph, and a question the next chat should be able to answer. Use the same database, group and registry throughout. [Versions and prereleases](VERSIONING.md)

## 1. Requirements and choices

Install Python 3.11+ and Neo4j 5.24+ on your workstation. Wary's graph connection uses plain Bolt on loopback. Check your GPU, local runtimes and available models before downloading anything. Use local judging or extraction wherever a model passes that role's checks at an acceptable speed. For a role your machine cannot handle, use your signed-in Claude Code (`claude-seat`) or Codex (`codex-seat`) account next. Use an API key if you choose metered inference. [Model routes](INSTALL.md) · [Discovery commands](../skills/wary-util-onboard/SKILL.md)

## 2. Install Python packages

Install the prebuilt wheel from PyPI (or from `dist/` inside the extracted release ZIP, which you can delete after setup finishes) into a dedicated virtual environment under `<WARY_ROOT>` (`%LOCALAPPDATA%\Wary` on Windows, `~/Library/Application Support/Wary` on macOS, `~/.local/share/wary` on Linux):

```powershell
py -3 -m venv "$env:LOCALAPPDATA\Wary\.venv"
& "$env:LOCALAPPDATA\Wary\.venv\Scripts\python.exe" -m pip --disable-pip-version-check install "wary-engine[local]==1.0.0a55"
# Or from an extracted release ZIP: ... install "dist\wary_engine-1.0.0a55-py3-none-any.whl[local]"
& "$env:LOCALAPPDATA\Wary\.venv\Scripts\wary.exe" setup --init --install-skills
```

```sh
python3 -m venv "$HOME/.local/share/wary/.venv"   # macOS: "$HOME/Library/Application Support/Wary/.venv"
"$HOME/.local/share/wary/.venv/bin/python" -m pip --disable-pip-version-check install "wary-engine[local]==1.0.0a55"
# Or from an extracted release ZIP: ... install "dist/wary_engine-1.0.0a55-py3-none-any.whl[local]"
"$HOME/.local/share/wary/.venv/bin/wary" setup --init --install-skills
```

When `WARY_STATE_ROOT` is unset, an installed wheel automatically defaults its home to `<WARY_ROOT>` from any working directory, installs a `wary` CLI shim on your user `PATH` by default (`--no-path` to opt out), copies durable kit assets (`skills/`, `docs/`, `example/`, `tools/chat-export/`, `screen/`, `README.md`, `AGENTS.md`, `Wary-Quick-Reference.pdf`, `Wary-Security-Guide.pdf`, `LICENSE`, `NOTICE`, `config/wary.yaml.example`) into `<WARY_ROOT>/kit/`, and creates a comments-only `data/screen.txt` template (fail-closed until you add local rules or confirm no confidential rules via `wary setup --screen`). `--install-skills` always creates and populates `~/.agents/skills/` (the shared cross-client skills directory used directly by Copilot, Cursor, and Gemini CLI) from `<WARY_ROOT>/kit/skills/` and links native skill directories where required (`~/.codex/skills/`, Antigravity `~/.gemini/config/skills/` unless already linked to `~/.agents/skills/`, `~/.codeium/windsurf/skills/`, and `~/.claude/skills/` when the `wary@wary` plugin is not enabled). When Claude Code has the `wary@wary` plugin enabled (installed by `wary connect`), Claude Code loads the skills through the plugin instead and Wary removes managed standalone duplicates from `~/.claude/skills/` only without touching `~/.agents/skills/`. Omit `[local]` only if you do not want local ONNX embeddings or MiniLM reranking. Run `wary --version` and `wary preflight --status` to confirm a clean slate.

**From a contributor Git checkout (without `dist/`):** during alpha, end users should install the prebuilt wheel from PyPI or the release ZIP (a bare GitHub source clone does not stage the 7 bundled root kit docs/PDFs under `wary/_kit/`). Contributors working in a full source checkout can run `python -m pip install -e ".[local]"` inside `.venv` and pass `--kit-root` or copy `config/wary.yaml.example` and `.env.example` manually if managing a custom state root via `WARY_STATE_ROOT`. Print the bundled template path anytime with:

```sh
python -c "from importlib.resources import files; print(files('wary').joinpath('config','wary.yaml.example'))"
```

## 3. Configure identity, secrets, and routing

`config/wary.yaml` holds non-secret provider, owner and server settings. Give `owner.slug` a stable value before ingest. Store passwords and API keys in Windows Credential Manager (built in on Windows), macOS Keychain (built in on macOS), or OS Keychain on Linux (`[local,keychain]`) using `wary setup --secrets --window --key NEO4J_PASSWORD` (pops open a clean terminal window so you can paste or type once and auto-close, automatically stripping any stale plaintext copy from `.env`). Never store passwords or API keys in plaintext `.env` files. Process environment values take precedence. `WARY_CONFIG` selects a particular YAML file and `WARY_ENV_FILE` selects a particular dotenv file.

Relative `--run` and `--registry` paths resolve under `<WARY_ROOT>` automatically (pass absolute paths if you want to place them elsewhere). For a source checkout where you want state outside the repo, set `WARY_STATE_ROOT` to your private state directory. Compare the configured target in `wary preflight --status` with the one you intend to use.

### Create the disposable Neo4j target

For a managed loopback Neo4j Community 5.24+ installation (recommended), download **Neo4j Community Server 5.26 LTS** from [Neo4j Deployment Center](https://neo4j.com/deployment-center/) or `https://dist.neo4j.org/` (verify its `.sha256` checksum; on Windows where `winget` or admin rights are blocked, download the official **Adoptium Temurin 21 portable ZIP** from `https://adoptium.net/temurin/releases/?version=21` and extract it into `%LOCALAPPDATA%\Wary\vendor\jdk`, which `wary database start` and `autostart` detect automatically without system `PATH` edits, or pass `--java-home PATH`; on macOS, install Java 21 via `brew install openjdk@21` and extract the 5.26 LTS tarball rather than running unversioned `brew install neo4j`, which installs 2025/2026+ CalVer), extract Neo4j (for example into `%LOCALAPPDATA%\Wary\vendor\neo4j` on Windows or `~/Library/Application Support/Wary/vendor/neo4j` on macOS), and run:

```sh
wary database start --home "PATH_TO_NEO4J_COMMUNITY"
```

That initializes loopback-only `neo4j.conf` on Bolt port **`19187`**, auto-generates a strong random `NEO4J_PASSWORD` straight into Windows Credential Manager (built in on Windows), macOS Keychain (built in on macOS), or OS Keychain on Linux when `[keychain]` (`keyring`) is installed (zero password typing needed; if you prefer to choose your own password first, run `wary setup --secrets --window --key NEO4J_PASSWORD`), writes only non-secret `NEO4J_*` and `WARY_LOCAL_NEO4J_*` connection settings into `.env`, sets the initial password, and waits for Bolt readiness. Run `wary database autostart` to register a non-admin, battery-safe sign-in task for Neo4j and `wary serve` (no elevation required on Windows), and `wary database stop` to shut it down cleanly.

Alternatively, if you run your own Neo4j Desktop or Community Server bound to loopback, verify `RETURN 1`, put the non-secret connection values in `.env` (use port `19187` for `wary database start`, or `7687` only if your own standalone Neo4j listens on the default Bolt port), and store your password in Windows Credential Manager / OS Keychain via `wary setup --secrets --window --key NEO4J_PASSWORD` (never plaintext in `.env`):

```dotenv
NEO4J_URI=bolt://127.0.0.1:19187
NEO4J_DATABASE=neo4j
NEO4J_USER=neo4j
GRAPHITI_GROUP_ID=wary-dev-walkthrough
```

If you use Docker instead, set `NEO4J_AUTH` privately in the launching shell to `neo4j/YOUR_DISPOSABLE_DATABASE_PASSWORD`. Publish only loopback ports:

```sh
docker run --name wary-walkthrough -p 127.0.0.1:19187:7687 -p 127.0.0.1:19474:7474 --env NEO4J_AUTH neo4j:5.26
```

For that mapping, use Bolt port `19187` in all examples and Neo4j Browser at `http://127.0.0.1:19474/browser/`.

### Troubleshooting Windows Java startup through Codex

A Java process started through Codex on Windows can fail while initializing a Java NIO selector with `Unable to establish loopback connection`. The stack trace may also contain `UnixDomainSockets` and `Invalid argument: connect`. [Codex issue #40902](https://github.com/openai/codex/issues/40902)

First open ordinary PowerShell from the Windows Start menu and repeat the failing command from the same folder with the same Java installation. If it succeeds there, use that terminal for setup.

For an affected Codex launch, retry with a temporary socket-directory override (`-Djdk.net.unixdomain.tmpdir=Z:/wary-nonexistent-socket-dir` in `JAVA_TOOL_OPTIONS` or before the main class / `-jar` on that one command). Use ordinary startup for subsequent runs.

## 4. Choose a source-adapter format

- `codex`: Native Codex rollout JSONL (`--ref codex:<relative-log-path>` required if copied outside `~/.codex/sessions`)
- `claude-code`: Native Claude Code transcript `<session-uuid>.jsonl`
- `antigravity`: Native Antigravity `transcript_full.jsonl` (refuses subagents and headless extractors; pass `--ref antigravity:<uuid>` if no UUID appears in path)
- `chat-export`: Normalized flat JSON (`chatgpt-native:<id>`, `claude-web:<id>`, `gemini-web:<id>`, `muse-web:<id>`, or `grok-web:<id>`). The bundled browser bridge in [tools/chat-export/README.md](../tools/chat-export/README.md) automates ChatGPT, Claude, Gemini, and Muse; `grok-web:<id>` is accepted for Grok flat JSON exports matching the shared schema.
- `chatgpt-export`: Official OpenAI `Settings -> Data Controls` `conversations.json` (single conversation or multi-chat with `--conversation-id <id>`, ref `chatgpt-export:<id>`)
- `claude-export`: Official Anthropic `Settings -> Export Data` `conversations.json` (single conversation or multi-chat with `--conversation-id <uuid>`, ref `claude-export:<uuid>`)
- `gemini-cli`: Gemini CLI `~/.gemini/tmp/*/chats/session-*.json` (ref `gemini-cli:<session-id>`)

## 5. Preview and admit one source

Pick a completed chat with a distinctive decision or correction. An assistant can suggest a recent human chat. Configure your confidential names and regex patterns in `data/screen.txt` (your onboarding agent can give examples, convert plain-English rules into tested regexes, and explain each rule before saving; for strict NDA literal names you prefer to keep out of cloud chat, edit `data/screen.txt` locally or run optional `wary setup --screen`). Use one `name: ...` or `pattern: ...` per line (for example `pattern: (?i)\bMATTER-[0-9]{4}\b`), or set `WARY_SCRUB_PATH` for another file. Scrub checks raw content and the source path and fails closed when zero active rules are loaded unless you explicitly confirm no confidential rules are needed (`policy: no-confidential-rules` in `data/screen.txt`) or pass `--no-screen-rules` on manual commands. A match holds the source out of ordinary verbatim extraction. Inspect the status, screen-file detection, policy, and rule counts before proceeding.

```sh
python -m wary.intake.scrub check "PATH_TO_TRANSCRIPT"
wary admit --kind codex --path "PATH_TO_TRANSCRIPT"
```

Substitute the adapter for your chat. Check the preview's native ID, message count and SHA-256. To approve those exact bytes, repeat the admission command with `--approve`. Keep the full returned `ref` for the ingest command. Run `wary preflight` and check that your selected source is eligible.

### Use OpenAI with a personal graph

In your private YAML, change the existing `llm.provider` and `embedder.provider` values to `openai`. Keep their provider definitions, including the sample's standard service tier. Store `OPENAI_API_KEY` in Windows Credential Manager / OS Keychain via `wary setup --secrets --window --key OPENAI_API_KEY` (never plaintext in `.env`). These saved choices also apply when the reader and hook start. The graph continues to run on your machine.

Replace `SOURCE_REF` with the one admission returned. This example previews an ingest capped at $0.80 and 40 calls. Change the limits to your own approved amount.

```sh
wary ingest --profile api --provider openai --run data/runs/walkthrough --group wary-dev-walkthrough --selection personal --ref SOURCE_REF --registry data/state/identity-walkthrough --neo4j-uri bolt://127.0.0.1:19187 --neo4j-database neo4j --dollars 0.80 --calls 40 --dry-run
```

Inspect the resolved destinations for extraction, identity, embedding and ranking. The dry-run estimate covers only part of the work. Paid recall has its own request path. To limit spending after ingest, configure the reader and hook budget before launching the client. [Budget settings](OPERATOR.md#share-an-api-budget-with-the-reader)

For a custom hosted endpoint (such as xAI / Grok at `https://api.x.ai/v1` with `XAI_API_KEY`, or OpenRouter / LiteLLM), configure its HTTPS URL, model names, dimensions, rates and endpoint-specific `api_key_env` in the provider blocks. Use a fresh database and registry when changing embedding spaces. [Configuration example](../config/wary.yaml.example)

### Configure local inference

Install the local extra (`pip install "wary-engine[local]==1.0.0a55"` or `pip install "dist/wary_engine-1.0.0a55-py3-none-any.whl[local]"`) and keep the two provider choices at `local`.
- **With a suitable GPU (recommended):** start a loopback OpenAI-compatible chat runtime (`:18082`, Ollama `:11434`, LM Studio `:1234`, or `llama-server` `:8080`). `wary setup --status` (add `--probe-local` on no-GPU machines) auto-discovers responding loopback servers and available model IDs, and `wary setup --init` seeds the discovered `llm.providers.local.api_url` and `model` into `config/wary.yaml` automatically; you can also override them explicitly with `WARY_LOCAL_LLM_URL`, `WARY_LOCAL_LLM_MODEL`, and (when your launcher sets `--api-key`) `WARY_LOCAL_LLM_API_KEY` (Wary sends `local-loopback` by default). Pair it either with a loopback `llama-server` Nomic embedding server on `18081` (`768` dims + `POST /tokenize`) plus MiniLM ONNX, or run `wary setup --download-cpu-onnx` to use in-process CPU ONNX Nomic embeddings alongside your GPU chat model without running a second embedding daemon.
- **Without a suitable GPU (CPU ONNX fallback):** run `wary setup --download-cpu-onnx` to download `nomic-embed-text-v1.5` (`model_quantized.onnx` + `tokenizer.json`) and `ms-marco-MiniLM-L6-v2` into `<state>/models/` and enable `embedder.local.backend: onnx` (`WARY_LOCAL_EMBEDDING_BACKEND=onnx`, `WARY_EMBEDDER_DIR`), eliminating the need for `llama-server` on CPU laptops.
- **Initialize a fresh empty local database before starting `wary serve`:** once your local embedding backend (`onnx` or `:18081`) is configured, run `wary database init-embeddings` on a verified-empty database to build Graphiti indexes and write `embedding-profile.json` (refuses populated unregistered or incompatible databases; do not run this on an `--profile api` OpenAI database).

Check the served model name and use the exact alias in the private environment (use Bolt port `19187` with `wary database start`, or `7687` only if using your own standalone Neo4j on the default port):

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

Use the ingest command above with `--profile local --provider local --dollars 0`. Confirm the dry run resolves to your loopback services. Use the empty-rebuild allowance only for the initial write to the fresh database, then remove it. To use the local model for turn-time selection, set `"judge": true` in the existing `data/state/memory/settings.json` after arming the hook. The default local selector uses MiniLM scores.

### Extract with a signed-in Codex or Claude account

Configure local embeddings (GPU `llama-server` on `:18081`, or CPU ONNX via `wary setup --download-cpu-onnx` when no suitable GPU is present) and MiniLM. Run `codex login status` (for `--provider codex-seat`) or `claude auth status` (for `--provider claude-seat`) in the same terminal and confirm the native CLI reports an active sign-in. Use a private state root and the database and registry matching your chosen embedding backend. (For optional immediate capture without waiting for nightly scheduled runs, you can also use the bundled [`wary-capture`](../skills/wary-capture/SKILL.md) skill via `wary ingest-live`.)

After approving a source, substitute its reference and your local target in this preview command (swap `--provider claude-seat` on Claude-only machines):

```sh
wary ingest --profile local --provider codex-seat --selection personal --ref SOURCE_REF --run data/runs/walkthrough --registry data/state/identity-walkthrough --group wary-dev-walkthrough --neo4j-uri bolt://127.0.0.1:19187 --neo4j-database neo4j --dollars 0 --calls 40 --dry-run
```

Check that the preview names the Codex CLI (`codex-seat`) or Claude Code CLI (`claude-seat`) for extraction, your local embedding backend and local MiniLM. With your approval, repeating the command without `--dry-run` sends the selected text to your signed-in CLI and uses your plan allowance at `$0` extra API spend. The call limit still applies. If the CLI rejects the model, set `llm.providers.codex-seat.model` or `llm.providers.claude-seat.model` in the private Wary configuration and preview again.

## 6. Extract and verify one source

Once you have approved the source, route and limits, repeat the dry-run command without `--dry-run`. Cloud ingestion sends the selected text to the provider. The run writes accepted artifacts under `data/runs/walkthrough/combined/`. Use `--manual-review` if you want governing and principles stages to wait for human edits.

Run `wary preflight --status --run data/runs/walkthrough`. Check the source outcome, budget and review queue. In Neo4j, run `SHOW INDEXES` and wait for the indexes to become online before starting the reader. Keep the admission and registry with the graph. [Refresh, review and recovery](OPERATOR.md)

## Keep your sessions current

After verifying one import, configure [scheduled session ingestion](OPERATOR.md#scheduled-session-ingestion). Approve the folders containing your sessions and the model route, graph target, and daily ingestion allowance. Wary can then capture new conversations and changed versions automatically; you do not need to approve each new hash individually. Repeated runs share the current local date's allowance, and unfinished work continues under the next date's allowance. Manual admission of one file still covers only its exact bytes. Use the same database, group, embedding space and identity registry as the reader.

Use `wary schedule configure`, `wary schedule autostart` (registers the daily OS task automatically via `conhost.exe --headless` on Windows, `launchd` on macOS, or `systemd` user timer on Linux), `wary schedule run --dry-run`, `wary schedule status`, and `wary schedule audit` on Windows, macOS, or Linux. The bundled Chrome/Edge/Brave extension and chat-export CLI can pull approved browser sites before ingestion. Select normal-window accounts with `--browser-site` and private-window accounts separately with `--private-browser-site`. The browser must be signed in and available during a pull. [Browser readiness and reminders](OPERATOR.md#scheduled-session-ingestion)

For another operating system or scheduler, configure the core policy with `wary schedule configure` and invoke `wary schedule run` from the same private state root and environment. The operator guide gives the commands and verification steps.

## 7. Connect your client and test real recall

Start the reader with the same state root, database, embedding configuration and group used for ingest. From the state root, for example:

```sh
wary serve --config config/wary.yaml --transport http --host 127.0.0.1 --port 18090 --group-id wary-dev-walkthrough
```

Check the configured database and group at `http://127.0.0.1:18090/health`. Register and trust the loopback read-only MCP reader in your client (trust is enabled by default; pass `--no-trust-mcp` to opt out):

```sh
wary connect --register-hook
```

Or register Codex manually:

```sh
codex mcp add wary --url http://127.0.0.1:18090/mcp/
codex mcp list
```

In the local Codex client, call MCP `get_status` to verify database connectivity and the pinned group. Ask for `search_claims` on the topic and verify a returned evidence UUID with `get_source_episodes`. This explicit lookup also works as the pilot for an MCP client without a Wary prompt hook.

For automatic recall in Codex, ensure the client process launching the hook sees the same `WARY_STATE_ROOT` as the reader. In the intended Codex home, enable `hooks = true` in the existing `[features]` table in `config.toml`. Merge the following command into `hooks.json`. Replace the example path with your venv's absolute `wary.exe` path (on macOS/Linux, use `.venv/bin/wary hook codex` or `.venv/bin/python -m wary hook codex` in `command`). Keep other client hooks intact.

```json
{
  "hooks": {
    "UserPromptSubmit": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "\"C:/path/to/wary/.venv/Scripts/wary.exe\" hook codex",
            "commandWindows": "& 'C:/path/to/wary/.venv/Scripts/wary.exe' 'hook' 'codex'",
            "statusMessage": "Wary memory",
            "timeout": 120
          }
        ]
      }
    ]
  }
}
```

Restart Codex and trust the exact command in Settings -> Hooks or the CLI hooks menu. If you run Neo4j via Docker (`:19474`) or Neo4j Desktop (`:7474`), you can also inspect the graph in Neo4j Browser (`wary database start` runs Bolt-only on `19187` with HTTP disabled by default).

1. `wary connect --register-hook` enables turn-time recall across all chats by default on fresh installs (on an upgraded install that previously used `wary hook off` or `wary hook arm`, run `wary hook on` to enable all-chat recall). With hosted selection, the current prompt, recent chat text and candidate memories can reach the provider.
2. In a fresh chat, ask a question that needs the admitted decision without giving away its answer. Compare the reply with the source speaker and wording using `get_source_episodes`. A receipt shows what the hook prepared. The reply shows what the agent used.
3. For the quiet control, open another fresh chat and ask an unrelated question. Open **Technical details** in its receipt and look for `no-match`, an empty `kept` list and zero source conversations. For the outage check, stop the disposable reader, submit a prompt in a fresh chat and verify that its receipt reports the outage without blocking the chat. Restart the reader and confirm a source read.

### Compare the first replies on your own decision

For a direct A/B comparison, ask the same question in two fresh chats with the same model and tool access: first with `wary hook off`, then with `wary hook on` (or `wary hook forget` followed by `wary hook arm 1` to isolate a single chat). Save their first replies, open the receipt link to inspect each supplied memory and its verbatim source quote, and compare the replies against the original source. For scripted local evaluation, you can also log a turn verdict via `wary hook feedback SESSION TIMESTAMP helped|none-helped|no-memory`.

### Other clients

- **Claude Code:** Run `wary connect --client claude --register-hook` in your local terminal (or approve that command by name when Claude Code's auto-mode classifier prompts because it updates `~/.claude/settings.json`). `wary connect` stages the native `wary@wary` plugin, adds both `mcp__wary__*` and `mcp__plugin_wary_wary__*` read-only trust rules by default (`--no-trust-mcp` to opt out), and enables turn-time recall on fresh installs.
- **Gemini CLI:** Run `wary connect --client gemini-cli --register-hook` to write `mcpServers.wary` (`httpUrl` + `trust: true` unless `--no-trust-mcp` is passed) and the `BeforeAgent` turn-time recall hook (`wary hook gemini-cli`) into `~/.gemini/settings.json`, and run `wary setup --install-skills --client gemini-cli` to create and populate `~/.agents/skills/` (the shared cross-client skills directory).
- **Cursor:** Run `wary connect --client cursor` to register `mcpServers.wary` in `~/.cursor/mcp.json`, and `wary setup --install-skills --client cursor` to create and populate `~/.agents/skills/`. Cursor uses Wary MCP tools and skills (no Wary prompt-hook adapter).
- **Windsurf:** Run `wary connect --client windsurf` to register `mcpServers.wary` (`serverUrl`) in `~/.codeium/windsurf/mcp_config.json`, and `wary setup --install-skills --client windsurf` to populate `~/.agents/skills/` and link `~/.codeium/windsurf/skills/`. Windsurf uses Wary MCP tools and skills (no Wary prompt-hook adapter).
- **GitHub Copilot Chat in local VS Code:** Run `wary connect --client copilot` to write `servers.wary` into VS Code User `mcp.json` and `mcpServers.wary` into `~/.copilot/mcp-config.json`, and run `wary setup --install-skills --client copilot` to create and populate `~/.agents/skills/`. Confirm server trust when VS Code prompts and use the `get_status`, `search_claims`, and `get_source_episodes` MCP tools plus global skills in `~/.agents/skills/`. No Wary prompt-hook adapter is registered for Copilot.
- **Antigravity:** Run `wary connect --client antigravity` (or add `http://127.0.0.1:18090/mcp/` under `mcpServers.wary` in `~/.gemini/config/mcp_config.json`), run `wary setup --install-skills --client antigravity` to populate `~/.agents/skills/` and link `~/.gemini/config/skills/` (unless already linked to `~/.agents/skills/`), and register `SessionStart` and `PreInvocation` command hooks in `~/.gemini/config/hooks.json` running `"<path-to-venv-python>" -m wary hook antigravity` (timeout `120`).

## 8. Upgrading Wary in place

On Windows, stop any running `wary serve` process (including one launched by `wary database autostart`) before upgrading so Windows does not fail with `WinError 32` on a locked `.venv\Scripts\wary.exe`:

1. Stop `wary serve` (and pause `Wary Services` autostart if enabled).
2. **If upgrading from `alpha.47` or earlier (`wary` -> `wary-engine` migration):** uninstall the legacy `wary` distribution inside `<WARY_ROOT>/.venv` *before* installing `wary-engine` so only one distribution owns `wary/` (`python -m pip uninstall -y wary`). If both were accidentally installed, run `python -m pip uninstall -y wary wary-engine` first. Your private `<WARY_ROOT>/data/` state (including `data/screen.txt`) stays untouched.
3. Install the new wheel inside your `.venv`: `python -m pip install --upgrade "wary-engine[local]==1.0.0a55"` (or `"dist/wary_engine-1.0.0a55-py3-none-any.whl[local]"` from a release ZIP) and verify `wary --version` prints `wary 1.0.0a55`. If an earlier interrupted upgrade left `~ary*` directories in `site-packages`, delete them and run `python -m pip install --force-reinstall --no-deps "wary-engine==1.0.0a55"`.
4. Run `wary setup --install-skills` and `wary connect --register-hook` to refresh global skills, clean up unmodified retired skill names, and update Claude Code's plugin cache.
5. Restart `wary serve` (and re-enable `wary database autostart` if used).

Run `wary --help` for the command list. [Daily operation](OPERATOR.md) · [Record contracts](RECORD-CONTRACT.md)
