# Changelog

All notable public changes to **Wary Engine** are recorded here. Wary Engine follows [Semantic Versioning](docs/VERSIONING.md); prerelease builds (`v1.0.0-alpha.NN` / PEP 440 `1.0.0aNN`) target the stable `v1.0.0` release.

Full release artifacts and per-file SHA-256 manifests (`PACKAGE-SHA256.json`) are published on [GitHub Releases](https://github.com/wary-engine/wary-engine/releases).

## [v1.0.0-alpha.54] (`1.0.0a54`) - 2026-12-18

- **Antigravity MCP config alignment:** `wary connect --client antigravity` now writes the active `~/.gemini/config/mcp_config.json` path (clearing any legacy `url` key beside `serverUrl`), and client detection recognizes `.gemini/antigravity`, `.gemini/antigravity-cli`, `.gemini/antigravity-ide`, and `.gemini/config` without false-matching `gemini-cli`.
- **Popup OS Credential Vault & native macOS Keychain:** Added `wary setup --secrets --window --key <NAME>` to open a dedicated local terminal window for one-shot password or API-key entry straight into Windows Credential Manager, native zero-dependency macOS Keychain (`/usr/bin/security`), or Linux OS Keychain (`[local,keychain]`), never writing secrets to `.env` and automatically scrubbing stale plaintext copies from `<WARY_ROOT>/.env` after a verified vault write. Managed `wary database start` continues to auto-generate a strong random Neo4j password straight into the OS vault by default.
- **Agent-led Step 3 screening onboarding:** Updated onboarding skills and guides so agents explain confidential screening in chat with concrete category examples, convert plain-English inputs into validated `name:` / `pattern:` regex rules, and show the full proposed block with plain-English explainers (what each rule matches and avoids) before locking `<WARY_ROOT>/data/screen.txt`, while keeping a short caveat for strict NDA literal names and optional `wary setup --screen` terminal entry.
- **Corporate & seat onboarding fixes:** Replaced the obsolete hardcoded `gpt-5.4-mini` Codex default with `codex-default` (deferring to the signed-in Codex CLI's active account model); added first-class portable JDK 21 ZIP discovery (`<WARY_ROOT>/vendor/jdk*` prioritized ahead of ambient `JAVA_HOME`, plus `--java-home PATH` and macOS `/usr/bin/java` stub filtering) for machines where `winget` is blocked; and reinforced read-only MCP auto-trust defaults across onboarding docs and `wary connect` status output.
- **Progressive-disclosure hook receipts:** Fresh `wary connect --register-hook` installs now enable readable progressive-disclosure Markdown hook receipts with 14-day automatic expiry (`diagnostics.receipt_context: true`, `diagnostics.retention_days: 14`) while keeping sibling `.json` traces compact and prompt-free (retaining exact delivered context under `diagnostics.full`).
- **Upgrade notes:** Re-run `wary setup --install-skills` and `wary connect --register-hook` after upgrading (Antigravity users should run `wary connect --client antigravity` to write `~/.gemini/config/mcp_config.json`). If an existing `config/wary.yaml` still specifies `gpt-5.4-mini` on `codex-seat`, replace it with `codex-default`.

## [v1.0.0-alpha.53] (`1.0.0a53`) - 2026-12-18

- Standardized global skill installation on `~/.agents/skills/`: `wary setup --install-skills` now always creates and populates `~/.agents/skills/` (repairing broken links and cleaning unmodified retired skills) so Copilot, Cursor, and Gemini CLI resolve straight to `~/.agents/skills/` while Codex, Windsurf, Antigravity, and non-plugin Claude link their native directories alongside it. Enabling Claude Code's `wary@wary` plugin removes standalone duplicates from `~/.claude/skills/` only and never orphans Copilot or wipes a shared `~/.agents/skills/` root.
- Added `shared_skills_dir` to `wary setup --install-skills --json` output and kept plain `wary setup --init` (without `--install-skills`) from touching `~/.agents/`.
- Added opt-in, default-off `--identity-context {legacy,complete-conversation}` source-context wiring across identity qualification and batch/live ingestion (`legacy` remains the default behavior while qualification runs complete).

## [v1.0.0-alpha.52] (`1.0.0a52`) - 2026-12-18

- Added Wave 1 multi-client connect and skill wiring (`cursor`, `gemini-cli` with `BeforeAgent` hook + `trust = true`, `windsurf`, and automated dual-file `copilot`) plus xAI/Grok BYOM template and `grok-web:` parity across intake, extraction, records, case studies, and floor spans.
- Added dynamic `httpx` / `httpx2` backend resolution in the Librarian runtime to match the installed OpenAI client transport.
- Hardened `wary database init` and `wary database init-embeddings` so foreign `WARY_ENV_FILE` targets and user-level roaming `wary.env` files are never overwritten.
- Hardened Stage-4 Scrub post-extraction review to supply safe triggered-rule metadata and redacted turns without leaking raw names or regex patterns.
- Added `CHANGELOG.md`, `CONTRIBUTING.md`, GitHub issue templates (`.github/ISSUE_TEMPLATE/`), and `Changelog` / `Funding` package URLs in `pyproject.toml`.

## [v1.0.0-alpha.51] (`1.0.0a51`) - 2026-12-17

- Added `wary database init-embeddings` for verified-empty local databases, strict loopback `wary-mcp` health probing in `wary connect`, GPU embedding probe-before-recommend, and truthful signed-out seat routing.
- Updated `End-User Quick Reference` and `Security & Scrubbing Architecture` one-page PDFs and release metadata parity across wheel and ZIP distributions.

## [v1.0.0-alpha.50] (`1.0.0a50`) - 2026-12-17

- Published initial public `wary-engine` prerelease package to PyPI alongside the unified cross-platform GitHub release ZIP.

## [v1.0.0-alpha.48] (`1.0.0a48`) - 2026-12-17

- Renamed the Python distribution package to `wary-engine` (`pip install "wary-engine[local]==..."`).
- Bundled `NOTICE` and the one-page `Wary-Security-Guide.pdf` alongside `Wary-Quick-Reference.pdf`.
- Shipped the 4-stage anonymized Scrub extraction pipeline (`flag -> deterministic [REDACTED_*] mask -> masked extraction -> Stage-4 inference sweep`) with a comments-only default `screen.txt` template and explicit solo opt-in.
- Hardened dispatch and checkpoint screening boundaries.

## [v1.0.0-alpha.47] (`1.0.0a47`) - 2026-12-16

- Added non-admin Windows autostart support (`wary database autostart` / `wary schedule autostart`).
- Hardened Claude plugin refresh and hook preservation across upgrades.

## [v1.0.0-alpha.46] (`1.0.0a46`) - 2026-12-16

- Added the one-page `Wary-Quick-Reference.pdf` guide to the release bundle.
- Added Claude skill deduplication, all-chats hook registration, seat-mode readiness checks, Windows snapshot path hardening, and wheel `_kit` link parity.

## [v1.0.0-alpha.40] (`1.0.0a40`) - 2026-12-15

- Unified cross-platform release ZIP (`Windows`, `macOS`, `Linux`) with embedded wheel, offline `wary example` demo, CPU ONNX embedding fallback, read-only loopback MCP server, `wary-capture` skill, and upgraded browser chat exporter (`tools/chat-export/`).
