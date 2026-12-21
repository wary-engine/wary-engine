# Changelog

All notable public changes to **Wary Engine** are recorded here. Wary Engine follows [Semantic Versioning](docs/VERSIONING.md); prerelease builds (`v1.0.0-alpha.NN` / PEP 440 `1.0.0aNN`) target the stable `v1.0.0` release.

Full release artifacts and per-file SHA-256 manifests (`PACKAGE-SHA256.json`) are published on [GitHub Releases](https://github.com/wary-engine/wary-engine/releases).

## [v1.0.0-alpha.56] (`1.0.0a56`) - 2026-12-21

- **Windows service shutdown & in-place upgrade fixes:** `Stop-ScheduledTask -TaskName "Wary Services"` now cleanly unwinds the managed `wary serve` reader on Windows via task-host watching (`WARY_WATCH_TASK_HOST=1`) so wheel upgrades do not stall on a locked `.venv\Scripts\wary.exe`; added an explicit `Already installed? Upgrade in place` branch to the setup runbook and agent guides; added an unmigrated Antigravity config fallback (`~/.gemini/antigravity`) and stale `gpt-5.4-mini` config warnings; and expanded the shipped V1 offline test suite (`29` test modules).
- **AI-first install guides (`INSTALL-HUMAN.md` retired):** Retired the legacy manual `INSTALL-HUMAN.md` document in favor of the human-first `/install/` guide, plain-English `install.md` router, and local agent runbook (`setup.md`, `AGENTS.md`, `docs/INSTALL-AGENT.md`).
- **Antigravity transcript fidelity:** Preserved Antigravity artifact review comments and `@[Quote]` text blocks across transcript intake and turn-time prompt parsers.
- **Browser chat-export `1.2.3` incognito setup:** Extension installation now opens extension details directly to the Incognito toggle (with a popup helper button) and updates `wary-util-chat-export` accordingly.
- **Scrubbed incremental projection & Stage-4 principle hardening:** Fixed `neo4j.Record` sanitized-coverage detection during incremental preparation, preserved verbatim `screen_passed` prefixes when previously clean transcripts later trigger Scrub, and aligned Stage-4 scrubbed non-owner `PRINCIPLE` stance downgrades with record validation.
- **Reconcile persistent packet excludes:** `wary/librarian/reconcile_pipeline.py` now automatically loads workspace `excluded_packets.txt` across reconcile staging and sweeps.
- **Extensibility skill guardrails:** Updated `wary-util-add-ide` with human-input surface audit and 0-char sweep checks.
- **Upgrade notes:** Stop any running `wary serve` process before upgrading the wheel on Windows (builds before `alpha.56` leave the reader alive after `Stop-ScheduledTask -TaskName "Wary Services"`), install `"wary-engine[local]==1.0.0a56"`, run `wary setup --install-skills` and `wary connect --register-hook` (`wary connect --client antigravity` on Antigravity), and restart services with `wary database autostart`.

## [v1.0.0-alpha.55] (`1.0.0a55`) - 2026-12-20

- **Core saved links & hybrid passage search:** Graduated saved links and hybrid `search_passages` (`12` core read-only MCP tools) into core V1 with fail-closed screening, publication and group-boundary enforcement, and temporal supersession filtering.
- **Re-judged hub-guarded 1-hop recall & supersession follow:** Enabled bounded 1-hop `NODE_HOP` expansion by default with hub guards, re-judging, explicit `replaces` supersession follow and `suspended_by` suppression, historical `before` replay, and separator-folded `resolve_nodes` matching with bounded `near_matches`.
- **Deep traversal & hybrid entity resolution:** Added `traverse_graph` under `--tool-profile full`, `resolve_nodes(mode="hybrid", center_node_uuid=...)` with adaptive vector widening, and opt-in walk telemetry/hook flags while keeping the default core Turn-1 footprint compact.
- **One-way read-only OKF & Markdown export:** Added `wary export --format okf|markdown` aligned with the OKF v0.3 strict schema and Obsidian-safe filename controls.
- **Local LLM discovery & Official MCP Registry manifest:** Added automatic loopback OpenAI-compatible runtime discovery with capability probes (`wary setup --status` / `--probe-local`) and generated release-pinned `server.json` with PyPI `mcp-name` parity.
- **Recall, scrub & hook hardening:** Exposed `graph_watermark` in `get_status`, unified headless `codex_exec` exclusion, normalized `EntityCatalog` aliases, bounded Stage-4 scrub post-check batching, preserved `LITERAL_ONLY_KINDS` and URLs in folds, added `--strict-scrub` forwarding, namespaced Cypher publication subqueries, fixed `search_claims` vector-index fallback cache eviction and `graph_health` zero-alias Cypher clause ordering, and ensured all four client hooks fail open cleanly and honor `WARY_HOOK_ENABLED=0`.
- **Backup, locking, scale & cross-platform hardening:** Added per-path cross-process locking with durable atomic writes (`fsync` + Windows retry), consistent lock ordering across backup/restore/reset/projection with archive-before-wipe and chunked Neo4j 5.26 transaction batching, indexed Cypher `UNION` rewrites and stripped embedding payloads on link/claim reads, tiled cosine fallback, `WeakKeyDictionary` driver caches, UTF-8/quoting hardening in generated Windows and POSIX scripts, leading `wary --state-root` forwarding and client-connect state-root binding, `tokenizers >= 1.0` compatibility, and loopback `127.0.0.1` bind, `Origin` refusal, `0600` descriptor files, and 256-bit Bearer-token hardening on the chat-export bridge.
- **Upgrade notes:** Stop any running `wary serve` process before upgrading the wheel on Windows, then run `wary setup --install-skills` and `wary connect --register-hook` to refresh bundled skills and hooks.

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
