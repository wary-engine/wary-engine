# Changelog

All notable public changes to **Wary Engine** are recorded here. Wary Engine follows [Semantic Versioning](docs/VERSIONING.md); prerelease builds (`v1.0.0-alpha.NN` / `v1.0.0-rc.N`, PEP 440 `1.0.0aNN` / `1.0.0rcN`) target the stable `v1.0.0` release.

Full release artifacts and per-file SHA-256 manifests (`PACKAGE-SHA256.json`) are published on [GitHub Releases](https://github.com/wary-engine/wary-engine/releases).

## [v1.0.1] (`1.0.1`) - 2026-12-29

Patch release removing first-time durable-group onboarding friction while keeping fail-closed group protection intact.

- **Single-step durable group authorization (`wary setup --authorize-group`):**
  - Added `wary setup --authorize-group [GROUP]` (defaulting to configured `graphiti.group_id` / `wary-memory`, with optional `--approval-words`) backed by atomic `wary.graph.records.authorize_durable_group()` writes to `data/state/destinations.json`, refusing unsafe names and disposable `wary-dev-*` prefixes while preserving existing entries and remaining idempotent on repeats.
  - Added `configured_group`, `durable_group_authorized`, `destinations_path`, and `durable_group_action` to `wary setup --status` (`--json` and plain text), and updated `ProjectionRefused` errors from `wary schedule configure --approve` and `wary ingest` to print the exact `wary setup --authorize-group <group>` command.
- **Aligned `wary-memory` onboarding across skills and runbooks:**
  - Updated `wary-util-onboard`, `README.md`, `AGENTS.md`, `docs/INSTALL-AGENT.md`, `docs/OPERATOR.md`, and `setup.md` so fresh personal installations authorize and write directly to `wary-memory` + `data/state/identity` without a throwaway split-group walkthrough or manual `destinations.json` hand-editing (keeping `wary-dev-walkthrough` strictly optional for disposable trials).
- **Upgrade notes:** Stop any running `wary serve` process before upgrading on Windows (`Stop-ScheduledTask -TaskName "Wary Services"` and confirm no `wary.exe` remains locked), install `"wary-engine[local]==1.0.1"` (or `"dist/wary_engine-1.0.1-py3-none-any.whl[local]"` from `Wary-v1.0.1.zip`), confirm `wary --version` prints `wary 1.0.1`, run `wary setup --install-skills` and `wary connect --register-hook` (`wary connect --client antigravity` on Antigravity), and restart services with `wary database autostart`.

## [v1.0.0] (`1.0.0`) - 2026-12-29

First stable **Wary Engine V1 Core** release (includes all `v1.0.0-rc.1` updates below, which remained internal-only and were superseded by `v1.0.0`).

- **Compact MCP claim payloads:**
  - `search_claims` and `get_node_claims` now return compact default payloads (trimming verbose internal extraction/UUID receipt metadata and capping inline quotes at `360` chars, with opt-in `verbose=True` for full receipts while keeping internal `hook_retrieve`, librarian, and inquiry callers on full fields), lowering multi-turn prompt tokens `9-21%` while improving multi-hop `StateMemBench` accuracy.
- **Opt-in clean-room `resonance` lens (`RS` prefix, `RESONANCE` kind):**
  - Captures genuine positive reactions, including understated praise (`"good looks"`, `"good man"`, `"ideal"`, `"beauty"`, `"heads up change"`) and positive reaction emojis while filtering out ironic/negative emojis, routine sign-offs, and negated or hypothetical lookalikes, feeding `brief_wins` and `wary case-studies`.
  - Off by default (`extract.lenses: []`); opt in via `config/wary.yaml` (`extract.lenses: [..., resonance]`, `llm.roles.resonance`), `WARY_LENSES`, or `wary ingest-live prepare --lenses resonance`. Writes `wary-record` with `wary_lens='resonance'` under its isolated `resonance` identity family, and registers `wary-resonance` in `records.SERVED` and `SIDE_CONTRACTS`.
- **Full `StateMemBench` (`n = 322`), live V1 benchmarks & contract docs:**
  - Updated `docs/BENCHMARKS.md` with full 5-model `StateMemBench` (`n = 322`, `6,440` evaluations across Anthropic, OpenAI, Google, and open local models, `27/27` quiet controls, `322/322` graph completeness), 3-lab diminishing-returns escalation cascades, unmodified live V1 40-turn hook replay, and deterministic zero-trust contract tables.
  - Updated `docs/RECORD-CONTRACT.md` and `wary-util-add-lens` with `resonance` (`RS` prefix) and `LENS_KINDS` parity.
- **Upgrade notes:** Stop any running `wary serve` process before upgrading on Windows (`Stop-ScheduledTask -TaskName "Wary Services"` and confirm no `wary.exe` remains locked), install `"wary-engine[local]==1.0.0"` (or `"dist/wary_engine-1.0.0-py3-none-any.whl[local]"` from `Wary-v1.0.0.zip`), confirm `wary --version` prints `wary 1.0.0`, run `wary setup --install-skills` and `wary connect --register-hook` (`wary connect --client antigravity` on Antigravity), and restart services with `wary database autostart`.

## [v1.0.0-rc.1] (`1.0.0rc1`) - 2026-12-27 (internal-only; superseded by `v1.0.0`)

- **Antigravity hook fidelity & Remote cloud chat export:**
  - Delivered Antigravity turn-time recall receipts via native `metadata.user_markdown` by default (sending only `<wary-memory>` to the model so thought summaries stay clean; `WARY_ANTIGRAVITY_DELIVERY=envelope` restores the legacy envelope) and neutralized delivery-envelope phrasing.
  - Preserved unanswered queued Antigravity `USER_INPUT` turns across trailing `GENERIC` / `SYSTEM_MESSAGE` steps and added opt-in prompt-free hook diagnostics (`WARY_ANTIGRAVITY_HOOK_TRACE=1`).
  - Added the Antigravity Remote (`antigravity.google.com/remote`) browser chat-export adapter (`tools/chat-export/antigravity.js`, extension/CLI wiring, `antigravity-remote:` prefix/intake/recurring parity, jspb wire payload handling, and resource-prefixed cloud UUID normalization).
- **Opt-in `state` lens, extraction quality & recall parity:**
  - Added the opt-in clean-room `state` extraction lens (`STATE_EVENT` / `ST` prefix, `extract.lenses` / `llm.roles.state` config, Stage-4 Scrub `related_entity` handling, Antigravity quote-block gating, and `wary-util-add-lens` skill roster parity) and included `STATE_EVENT` in `NODE_HOP_KINDS` and `node_reads.DEFAULT_KINDS`.
  - Prevented URL, file-URI, deliverable-list, and prose `Software` node-name bloat across lens extraction, link extraction, and record normalization; aligned `layer_standing.SUBJECT_TYPES` with canonical `records.SUBJECT_TYPES`; and preserved named household holders while guarding unstated brands in `world` lens `OWNS` claims.
- **Live capture, reconciliation & backup reliability:**
  - `wary ingest-live` now freezes approved source bytes into `source-snapshots/` before admission, preserves Antigravity session UUID titles, allows additive `native_model` metadata, and fails fast on provenance mismatch.
  - Isolated batch witness conflicts in `wary reconcile` so sibling packets continue cleanly and added reversible `wary reconcile archive-errors` for process-error triage without touching completed proposals or held runs.
  - Optimized `python -m wary.graph.backup` to avoid crawling the full `data/` tree when checking uncommitted planned revisions.
- **Documentation & onboarding collateral:**
  - Simplified `Wary-Quick-Reference.pdf`, aligned web-guided install prompts to `https://waryengine.com/install.md`, and tightened neutral user-confirmation phrasing across install guides and onboarding skills.
- **Upgrade notes:** Stop any running `wary serve` process before upgrading on Windows (`Stop-ScheduledTask -TaskName "Wary Services"` and confirm no `wary.exe` remains locked), install `"wary-engine[local]==1.0.0rc1"` (or `"dist/wary_engine-1.0.0rc1-py3-none-any.whl[local]"` from `Wary-v1.0.0-rc.1.zip`), confirm `wary --version` prints `wary 1.0.0rc1`, run `wary setup --install-skills` and `wary connect --register-hook` (`wary connect --client antigravity` on Antigravity), and restart services with `wary database autostart`.

## [v1.0.0-alpha.58] (`1.0.0a58`) - 2026-12-22

- **Currency review, multi-pair apply, recall ranking & benchmark parity:**
  - Fixed multi-pair shared-endpoint `wary currency apply` batches with receipt-bound batch verification and per-pair hold isolation so in-batch updates do not self-invalidate sibling pairs or cascade-abort unrelated families while keeping replays idempotent; prevented currency candidate-pair starvation and livelock under `--max-pairs` and `--group-k` via round-robin group admission; added `suspended_by` exclusion parity to `currency.graph_rows()`; and failed closed before send (`NotSentError`, zero ledger or failed-call writes) if native `/v1/decisions` is configured under concurrent budget or ledger enforcement.
  - Hardened `assemble(judge=False)` and ambient recall ranking (`ambient_pool`, floor-only `exclude_kinds` protection, optional PPR seed-weight support in `_personalized_pagerank`, and historical relation pruning), and updated `model_benchmark.qualify()` to accept omitted empty judge tiers matching `hook_select`.
- **Ingest preflight, saved-link passage integrity & reconciliation visibility:**
  - Added zero-network fail-fast local Neo4j target and embedding-profile preflight in `wary ingest` before creating run directories or dispatching extraction calls.
  - Stamped deterministic UUIDs on `PASSAGE_OF` edges across link extraction, guarded indexed passage documents against accidental retirement in `wary fold`, and exposed passage counts to reconciliation and node reads.
- **Audit hardening, screening diagnostics & cold-consumer polish:**
  - Serialized and atomically wrote retained `failed-batches/` IO under cross-process locking in `judge_identity` (delegating all failed-batch ledger rows through `reconcile_ledger` with zero duplicate rows or torn reads); deferred `wary schedule configure --browser-site --approve` directory creation until after validation and durable-group approval checks; and extended Stage-4 scrub post-check packets to include `actor_name`, `uncertainty`, and `ended_evidence` under fail-closed screen checks.
  - Distinguished malformed `WARY_SCRUB_PATTERNS` env errors from `data/screen.txt` errors in `wary setup --status` without echoing confidential terms; accepted `policy: no-confidential-rules` cleanly in `wary setup --screen`; printed explicit `onnx:` status in non-JSON `wary setup --download-cpu-onnx`; routed Antigravity hook env toggles through `owner.env()`; added verified SHA-256 digests to the bundled Lantern example receipt; and updated the review-queue apply hint to `wary currency apply`.
- **Includes all `v1.0.0-alpha.57` cold-surface updates** (kept internal-only and superseded by `v1.0.0-alpha.58`): `wary-memory` fresh-install default group, 3-step Day-1 `README.md` Quickstart + `docs/OPERATOR.md`, bare-clone `setup.py` `wary._kit` staging, compact `wary --help` + `wary ops`, updated `server.json`, and feature-named tests.
- **Upgrade notes:** Stop any running `wary serve` process before upgrading on Windows (builds before `alpha.56` leave the reader alive after `Stop-ScheduledTask -TaskName "Wary Services"`), install `"wary-engine[local]==1.0.0a58"`, run `wary setup --install-skills` and `wary connect --register-hook` (`wary connect --client antigravity` on Antigravity), and restart services with `wary database autostart`. Fresh `wary setup --init` writes `group_id: wary-memory`; disposable trials pass `--group wary-dev-walkthrough`, and durable scheduled capture requires `data/state/destinations.json` approval before `wary schedule configure --approve`.

## [v1.0.0-alpha.57] (`1.0.0a57`) - 2026-12-22 (internal-only; superseded by `v1.0.0-alpha.58`)

- **Cold-consumer front door, defaults & packaging:**
  - Flipped fresh-install `config/wary.yaml` default from `wary-dev-local` to `wary-memory`, and made `wary schedule configure --approve` fail fast against unapproved durable groups (`data/state/destinations.json`) instead of failing later at scheduled run time.
  - Added `setup.py` staging root docs, PDFs, and skills into `wary._kit` so `pip install .` and `pip install git+https://...` work cleanly from a clone (refreshing `build/lib/` on rebuilds while keeping PyPI `METADATA` link rewriting separate), and removed the stale bare-clone `pip install .` warnings.
  - Reorganized `README.md` into a 3-step Day-1 Quickstart leading with local `AGENTS.md` / CLI install (remote `https://waryengine.com/install/` prompt secondary), moving dense multi-client, device, and flag details into `docs/OPERATOR.md#installation-and-client-reference`.
  - Compacted `wary --help` around Day-1 core commands with a non-breaking `wary ops` alias and `wary --help --all`, updated `server.json` to note it attaches to an initialized local Neo4j graph, and renamed sprint-named shipped tests to feature names (`test_client_and_vault_onboarding.py`, `test_multi_client_connect.py`).
- **Currency review, supersession parity & hook guards:** Wired read-only currency review staging (`--currency judge`, never auto-applied) and `currency-latest.json` surfacing into `wary schedule`; closed `suspended_by`/`replaced_by` read-path parity across `prepared_view`, `node_reads`, `brief_patterns`, `graph_health`, `assertion_reader`, and historical `audit --at`; added `entity_name_embedding` vector index DDL; fixed `PROJECT_STATE` routing and calibrated `similar` `NODE_HOP` seeding; accepted omitted empty tiers on two-question route judge replies; and hardened hook guards across Codex, Gemini CLI, and Antigravity.
- **Scrub, multi-window ingestion, fold & correspondence hardening:** Hardened `ScreenList.load()` (preserving literal `#` in `name:`/`pattern:`), failed closed in `quote_is_untouched()` when `bounds is None`, expanded `assert_dispatch_screen_clean()` to cover all non-transport payload fields, and fixed the `Lantern-recall-example.html` relative link; quarantined clean in-window per-record contract defects at `records.accept()` without relaxing cross-window scope guards; scoped `wary fold` backup checks to mutated records only and raised backup freshness limit to 24h; failed open on confirmation words asked as questions; optimized correspondence manifest validation and `PART_OF` cycle checks to `O(N)`; and wired local `reasoning_effort` and context-window headroom alignment in `wary/extract/links.py`.
- **Platform, client & API default updates:** Fixed Python 3.11 syntax, Windows UTF-8 stdout reconfiguration, and Linux CI failures; wrote canonical `url` in Antigravity MCP config; updated OpenAI API defaults to `gpt-6.1-terra` / `gpt-6-luna` with billing/reasoning support; and updated `docs/BENCHMARKS.md` with LongMemEval-S 102-Q spectrum and 6-model paired results.
- **Upgrade notes:** Not published externally; upgrade directly to `v1.0.0-alpha.58` (`1.0.0a58`) above.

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
