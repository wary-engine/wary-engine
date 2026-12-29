# Chat Export Tools (`tools/chat-export/`)

[Wary README](../../README.md) · [Installation](../../docs/INSTALL.md) · [Chat export skill](../../skills/wary-util-chat-export/SKILL.md) · [Operator guide](../../docs/OPERATOR.md)

Capture selected ChatGPT, Claude, Gemini, Muse, and Antigravity Remote browser conversations and generated artifacts into validated flat JSON and companion files, ready for Wary admission. Use the bundled extension and local CLI for selected chats or recurring account pulls.

**For people:** Choose the smallest needed export, inspect dry-run counts, preserve downloaded JSON and companions together, validate locally, then approve only the intended source bytes. Browser-console scripts run in a signed-in session and should be treated as sensitive code; inspect the local script before pasting it.

**For agents:** Explain the script, expected files, failure conditions, and exact commands. Do not execute code in a signed-in browser, enumerate private conversations, retrieve cookies/tokens, or start bulk export without the owner's explicit approval and an appropriate authorized browser tool. Do not imply a dry run authorizes export or that a partial listing represents deletion.


Self-contained browser exporters and local Python validation/sorting utilities for capturing active branches and generated artifacts from `claude.ai`, `chatgpt.com`, `gemini.google.com`, `muse.ai`, and `antigravity.google.com` into flat JSON files compatible with `wary admit --kind chat-export`.

These scripts run strictly inside your signed-in browser tab so session cookies and access tokens never leave the page. Never extract cookies or bearer tokens to external scripts or shells.

## Contents

- [`cli.py`](cli.py) — Standalone, provider-agnostic autonomous CLI (`status`, `list`, `export`, `bulk`, `stop`). Runs from any terminal, AI coding agent, or scheduled task without browser Save As prompts.
- [`bridge_host.py`](bridge_host.py) — Local Native Messaging stdio host (pure Python stdlib) that streams exported JSON and chunked binary companions straight to disk with SHA-256 verification and Bearer-authenticated loopback RPC.
- [`install_bridge.py`](install_bridge.py) — One-command installer (`install`, `status`, `uninstall`) that registers `dev.wary.chat_export` for Chrome, Edge, and Brave on Windows, macOS, or Linux.
- [`extension/`](extension/manifest.json) — Minimal local MV3 extension scoped strictly to `https://chatgpt.com/*`, `https://claude.ai/*`, `https://gemini.google.com/*`, `https://muse.ai/*`, and `https://antigravity.google.com/*` (zero external network calls; session cookies and tokens stay in the browser tab).
- [`chatgpt.js`](chatgpt.js) — Single/multi-chat exporter for `chatgpt.com` (active branch via `current_node -> parent`, Deep Research reports, sandbox interpreter files, upload metadata).
- [`claude.js`](claude.js) — Single/multi-chat exporter for `claude.ai` (active branch via `current_leaf_message_uuid`, created output files, legacy artifacts, compose drafts, published links, extracted attachments).
- [`gemini.js`](gemini.js) — Single/multi-chat exporter for `gemini.google.com` (`MaZiqc` listing + `hNvQHb` turn retrieval using in-page `WIZ_global_data` CSRF token).
- [`muse.js`](muse.js) — Live session exporter for `muse.ai` (runs in a **visible foreground tab** over the page's own gateway socket; use `--site muse` explicitly since `--site all` defaults to background-safe sites).
- [`antigravity.js`](antigravity.js) — Cloud Remote Agent exporter for `antigravity.google.com/remote` (queries cloud Remote Agent runs via in-page `JetskiRemoteAgentProxyService` RPCs, excluding local `rc~` Remote Control sessions whose transcripts live on disk).
- [`muse_eyi.py`](muse_eyi.py) — Offline converter for Muse's first-party "Export Your Information" (EYI) zip archive (extracts workspace files alongside flattened turns; keep output outside live `chat-exports/` to avoid duplicating live pulls).
- [`bulk.js`](bulk.js) — Whole-account / incremental (`updatedSince`) enumerator and rate-limit-aware streaming or JSONL bundler (`window.__bulk`).
- [`unbundle.py`](unbundle.py) — Splits `.jsonl` bundles safely on literal `\n` (`python -I unbundle.py <bundle.jsonl> <dest_dir>`).
- [`validate.py`](validate.py) — Verifies JSON structure, message IDs/timestamps, counts, and SHA-256 checksums of companion binary files (`python -I validate.py <dir-or-file>`).
- [`finalize.py`](finalize.py) — Validates incoming files, sorts validated exports into `<root>/<site>/<project-slug>/`, and writes an inventory JSON (`python -I finalize.py <export_root> <inventory.json> validate.py`).

## Autonomous CLI (Recommended — Provider-Agnostic)

Runs identically from Antigravity, Codex, Claude Code, Cursor, terminal, or Task Scheduler / cron without relying on any AI provider's browser tool or triggering Chrome, Edge, or Brave Save As prompts.

### One-time setup

1. Register the local Native Messaging host (Chrome, Edge, and Brave):
   ```bash
   python tools/chat-export/install_bridge.py install
   ```
2. Open `brave://extensions`, `chrome://extensions`, or `edge://extensions`, enable **Developer mode**, click **Load unpacked**, and select `tools/chat-export/extension/`.
   `extension/manifest.json` includes a **public** RSA `"key"` (not a secret) so Chrome, Edge, and Brave assign the deterministic unpacked extension ID `bdaginmdpkmhpbeidkhcjkdonhnemlhk` and bind automatically on load. On a fresh install, the extension automatically opens its Details page (`chrome://extensions/?id=bdaginmdpkmhpbeidkhcjkdonhnemlhk`) so you can flip **Allow in Incognito** (Brave: **Allow in Private**, Edge: **Allow in InPrivate**) in one click; Chromium does not permit extensions to enable private-window access without that user toggle.
3. Verify connectivity and sign-in state (pass `--site chatgpt`, `claude`, `gemini`, `muse`, or `antigravity` if you only use a subset of sites):
   ```bash
   python tools/chat-export/cli.py status --site chatgpt
   ```

### Two ChatGPT accounts

The CLI selects normal browser windows by default. Pass `--incognito` **before** the command to use only an already-open private window, for example `python cli.py --incognito status --site chatgpt`. If private-window access is still off, the extension opens its Details page directly on fresh install (or via **Enable in Private / Incognito** in the toolbar popup, or on the first `--incognito` command without `--no-open`) so you can flip the browser toggle in one click. Reload the extension after installing an update. An unavailable private session fails instead of switching to the normal account.

Use a separate destination, inventory, and state file for each account. A bulk run binds its checkpoint to the site's native user ID before exporting and refuses to continue if another account is signed in. Checkpoints without an account ID require a full account-bound listing before incremental capture can advance. Keep private-account listing comparisons in a separate run directory too.

Configure these lanes with `wary schedule configure --browser-site chatgpt --private-browser-site chatgpt`, along with your source folders and daily limits. `wary schedule browser-pull` captures the approved accounts when you are signed in. After a successful pull, you can close the private window; reopen and sign in for the next pull. Missing browser access or sign-in is reported as an action to resolve. See [scheduled ingestion](../../docs/OPERATOR.md#scheduled-session-ingestion) for complete commands.

### Legacy chat access failures

When the CLI observes HTTP 401/403 in bulk progress, it requests a graceful stop and preserves completed files. An already-started or paced read may finish before the stop takes effect. Check the signed-in browser page before resuming. If opening that exact conversation makes it readable, `python cli.py export --site chatgpt --id <native-id> --open-chat --dest <folder>` opens one temporary background conversation tab, verifies the signed-in account, exports, and closes only that temporary tab. It does not solve verification challenges or change access permissions. Keep the normal pacing between recovery calls.

### Running exports via CLI

- **Single / selected chats** (auto-resolves titles via dry-run, streams files directly to disk, validates automatically):
  ```bash
  python tools/chat-export/cli.py export --url https://chatgpt.com/c/<id> --dest sources/exports/_incoming
  ```
- **Incremental or bulk pull.** The first pull creates a baseline. Subsequent pulls use the saved timestamp, validate the exports, and can compare complete listings from the same site for chats that are no longer listed.
  ```bash
  python tools/chat-export/cli.py bulk --site chatgpt --dest sources/exports/chat-export-2026-11-24 --incremental --state-file data/runs/chat-export-state.json --update-state
  ```
- **Canary run.** Limit the export to three chats per selected site. A capped run leaves the incremental timestamp in place.
  ```bash
  python tools/chat-export/cli.py bulk --site chatgpt --dest sources/exports/canary --max-chats 3
  ```

If you stop a bulk pull, rerun the same command with the same destination and state file. The CLI uses the previous timestamp and skips chat IDs already saved in that destination. It advances the timestamp after an uncapped pull reports completion and full listing coverage.

## Manual Console Fallback — Single-Chat Export

**Recommended first path.** This limits scope and makes it easier to match the exported conversation with its owner, source identity, and native timestamps. If you only need one example for the [installation walkthrough](../../docs/INSTALL-AGENT.md), don't start with an account-wide export.


1. Open a signed-in tab on `https://chatgpt.com`, `https://claude.ai`, `https://gemini.google.com`, `https://antigravity.google.com/remote`, or a visible foreground `https://muse.ai` tab.
2. Paste the full contents of [`chatgpt.js`](chatgpt.js), [`claude.js`](claude.js), [`gemini.js`](gemini.js), [`muse.js`](muse.js), or [`antigravity.js`](antigravity.js) verbatim into the browser console (keep non-ASCII escapes such as `\ue200`/`\ue201` intact — copy raw text rather than letting an editor re-encode them).
3. Run the exporter:
   - ChatGPT: `await exportChatGPT([{ id: '<conversation-id>', name: 'chatgpt-my-topic', relation: null }])`
   - Claude: `await exportClaude([{ id: '<conversation-uuid>', name: 'my-topic', relation: null }])`
   - Gemini: `await exportGemini([{ id: '<conversation-id>', name: 'gemini-my-topic', relation: null }])`
   - Muse: `await exportMuse([{ id: '<session-uuid>', name: 'muse-my-topic', relation: null }])` (or enumerate via `await museSessions()`)
   - Antigravity Remote: `await exportAntigravity([{ id: '<conversation-uuid>', name: 'antigravity-my-topic', relation: null }])` (or enumerate via `await antigravityList()`)
   - Pass `{ dryRun: true }` as the second argument to inspect titles and counts before downloading.
4. Put the downloaded JSON and its companion files together in `sources/exports/_incoming/`, then validate them:
   ```bash
   python -I tools/chat-export/validate.py sources/exports/_incoming
   ```

## Whole-Account / Bulk Export

**Use only when the owner actually wants broad coverage.** Listing and capture are separate operations, and both may be incomplete. Keep every listing's `complete` and `issues` information, and treat HTTP 429 as a stop/cooldown condition rather than something to circumvent.


1. Paste [`chatgpt.js`](chatgpt.js), [`claude.js`](claude.js), [`gemini.js`](gemini.js), [`muse.js`](muse.js), or [`antigravity.js`](antigravity.js), followed by [`bulk.js`](bulk.js), in the signed-in tab.
2. Enumerate chats: `await bulkList()` (or `await bulkList({ updatedSince: '2026-10-01T00:00:00Z' })` or `{ skip: ['abcd1234'] }`).
   Check `complete` before comparing the list to an earlier capture. Each listing records the source counts and any failed page, repeated cursor, or pagination cap in `issues`. A partial list cannot establish that a chat was deleted.
3. Start chunked collection without `await`: `bulkStart({ flushEvery: 100 })`, and monitor progress with `bulkStatus()` (pause/stop cleanly with `bulkStop()`). Each 100 chats downloads as one `.jsonl` bundle plus companion binaries.
   If enumeration hit HTTP 429, `bulkStart()` saves the partial listing and stops. Rerun `bulkList()` after cooldown. A persistent HTTP 429 during a chat stops collection at that chat. Resume with `bulkStart()` after cooldown.
4. Save each downloaded bundle under `sources/exports/` and unpack it into the landing folder using `\n`-only splitting (chat payloads can contain Unicode line/paragraph separators `U+2028`/`U+2029` that `splitlines()` would break):
   ```bash
   python -I tools/chat-export/unbundle.py sources/exports/chatgpt-bundle-part1.jsonl sources/exports/_incoming
   ```
5. Validate and organize sorted chats:
   ```bash
   python -I tools/chat-export/finalize.py sources/exports sources/exports/inventory.json tools/chat-export/validate.py
   ```
   The inventory retains listing completeness. Finalization reports incomplete new listings as failures and keeps validated chat exports. Historical listings show unknown completeness.
6. Admit individual clean chats into Wary Engine:
   ```bash
   wary admit --kind chat-export --path sources/exports/chatgpt/no-project/chatgpt-my-topic-12345678.json --approve
   ```

## Notes & Limits

**Validate the capture independently.** Even a successful download may exclude information types below. An export is source evidence, not a claim that all historical context is recoverable.


- Reasoning blocks, tool inputs/outputs, project knowledge files, ChatGPT canvas docs, and published-artifact external web pages are excluded; native text, attachment metadata, extracted attachment text, Deep Research reports, and generated file references are preserved.
- Official account archive downloads (`Settings -> Data Controls` on ChatGPT or `Export Data` on Claude) can also be admitted directly without running browser scripts using `wary admit --kind chatgpt-export` or `--kind claude-export` with `--conversation-id <id>`.
- ChatGPT applies strict rate limits after ~200 requests; pace bulk runs conservatively (e.g. `window.__pace = { gap: 10000, floor: 10000, jitter: 5000, slowOn429: true, streak: 0, waits: 0 }`) and stop/slow on HTTP 429 rather than hammering the endpoint.
