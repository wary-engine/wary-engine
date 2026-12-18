# Changelog

All notable public changes to **Wary Engine** are recorded here. Wary Engine follows [Semantic Versioning](docs/VERSIONING.md); prerelease builds (`v1.0.0-alpha.NN` / PEP 440 `1.0.0aNN`) target the stable `v1.0.0` release.

Full release artifacts and per-file SHA-256 manifests (`PACKAGE-SHA256.json`) are published on [GitHub Releases](https://github.com/wary-engine/wary-engine/releases).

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
