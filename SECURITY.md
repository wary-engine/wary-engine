# Security Policy

## Supported Versions

Security fixes apply to the latest `v1.x` release on the `main` branch.

## Reporting a Vulnerability

Do **not** open a public GitHub issue for security vulnerabilities.

Use **GitHub Private Vulnerability Reporting** (`Security` -> `Advisories` -> `Report a vulnerability` on this repository). Include:

- Affected component, command, or file path
- Minimal reproduction steps or proof of concept
- Expected versus observed security boundary behavior

Reports are acknowledged as promptly as possible, and coordinated disclosure follows once a fix is verified.

## Security Architecture & Boundaries

Wary Engine is designed for **local, single-user operation** over private conversational archives. Its core enforcement boundaries are deterministic code, not prompt instructions:

1. **Loopback-only HTTP/MCP listeners:**
   - `wary serve` (`wary/recall/serve.py`) refuses non-loopback hosts for HTTP and SSE transports (`127.0.0.1`, `::1`, or `localhost` only), is pinned to one configured Neo4j group, registers strictly read-only tools (`readOnlyHint=True`, `destructiveHint=False`), and enforces zero write/delete tools via `restrict()`.
   - Local inference (`wary/extract/local_profile.py`) restricts HTTP requests to explicit numeric loopback origins with `trust_env=False` and `follow_redirects=False`.
   - *Trust boundary:* Loopback listeners do not authenticate other local OS processes under the same host/user; keep Wary on a trusted workstation and do not reverse-proxy `wary serve` onto a shared network without independent authentication.

2. **Pre-extraction screening & byte-pinned admission:**
   - `wary admit` (`wary/intake/admit.py`) requires explicit `--approve` and pins each admitted transcript to its native identity and SHA-256 hash; modified bytes fail closed during preflight (`wary/intake/personal_sources.py`).
   - `wary schedule configure --approve` grants separate standing permission for current and future session versions within named folders and for recurring pulls from explicitly selected browser sites/accounts. Recurring capture freezes and screens each version before its exact-byte admission. The approved inference route, graph target and daily allowance remain binding; individual source withdrawals remain effective.
   - `wary/intake/scrub.py` screens raw transcripts and metadata against owner-defined confidential names and regexes (`data/screen.txt` and `WARY_SCRUB_PATTERNS`) before extraction or cloud dispatch. When a capture flags: (a) native raw-tool occurrences verified bit-for-bit by an operator `--screen-review` across Codex, Antigravity, Claude Code, or Gemini CLI transcripts pass cleanly; otherwise (b) extraction runs a 4-stage anonymized pipeline—flag, deterministic `[REDACTED_*]` dialogue masking (without copying unmasked transcripts into run directories), masked extraction, and Stage-4 post-extraction inference check—projecting only one `sanitized_note` episode plus surviving records with explicit `scrub_impact` and non-verbatim marking where modified. Standalone note-only cloud summarization still requires `--send-cloud`.

3. **Browser-tab credential isolation (`tools/chat-export/`):**
   - The bundled MV3 extension (`tools/chat-export/extension/manifest.json`) restricts `host_permissions` strictly to `https://chatgpt.com/*`, `https://claude.ai/*`, `https://gemini.google.com/*`, `https://muse.ai/*`, and `https://antigravity.google.com/*`, makes zero third-party network calls, and runs exporters inside signed-in tabs so cookies and session tokens never cross the Native Messaging boundary.
   - `tools/chat-export/bridge_host.py` listens on an ephemeral `127.0.0.1` port, requires a per-process 256-bit Bearer token stored in a `0600` user-local descriptor file, rejects any request with a browser `Origin` header (`403`), enforces plain leaf filenames (blocking path traversal and dotfiles), verifies SHA-256 and byte length on streamed transfers, and writes atomically via `os.replace()`.

4. **Credentials, secrets, and zero telemetry:**
   - Secrets (`NEO4J_PASSWORD`, `OPENAI_API_KEY`, BYOM endpoint keys) belong in Windows Credential Manager, macOS Keychain, OS keychain (`keyring`), or explicit process environment variables, never in `config/wary.yaml` or plaintext `.env` files. Windows Credential Manager and macOS Keychain work natively with no extra dependency; Linux OS keychain support uses the optional `keyring` extra (`pip install -e ".[keychain]"`). Non-OpenAI endpoints must declare their own `api_key_env` and cannot reuse `OPENAI_API_KEY` (`wary/extract/runtime_profile.py`).
   - `WARY_NO_DOTENV=1` blocks both Wary and third-party bare `dotenv.load_dotenv()` calls (`wary/__init__.py`).
   - `scripts/check_no_push.py` scans outgoing Git objects for `.env`, `wary.env`, `wary.yaml`, `**/wary/config.yaml`, `data/`, `sources/`, SQLite databases and `-wal`/`-shm`/`-journal` sidecars, raw bundles, private keys, and API tokens. Wire it as a local `pre-push` hook with: `printf '#!/usr/bin/env sh\npython scripts/check_no_push.py "$@"\n' > .git/hooks/pre-push && chmod +x .git/hooks/pre-push` (or run `python scripts/check_no_push.py --target .` directly on Windows).
   - Wary Engine itself sends **zero telemetry** and writes model audit receipts strictly to local JSONL (`model-receipts.jsonl`). Upstream `graphiti-core` telemetry is disabled by default across both `local` and `api` profiles (`GRAPHITI_TELEMETRY_ENABLED=false` in `wary/__init__.py` and `wary/extract/runtime_profile.py`, plus `HF_HUB_OFFLINE=1` / `TRANSFORMERS_OFFLINE=1` in local mode).

5. **What reaches an external provider (when using hosted routes):**
   - Local model routes keep all Wary inference and embedding traffic on loopback (a hosted AI client still handles its own conversation).
   - Hosted extraction sends approved, screened dialogue to the configured provider. Paid retrieval can send search queries and candidate passages, and a hosted hook selector can receive the current prompt, recent chat context, and candidate memories. The AI client receives any memory block the hook prepares, including its receipt link. Configure a shared budget ledger across reader and hook processes when capping paid recall ([reader and hook budgets](docs/OPERATOR.md#share-an-api-budget-with-the-reader)) and review retained local copies ([retention & withdrawal](docs/OPERATOR.md#track-retained-copies)).
