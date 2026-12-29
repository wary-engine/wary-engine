---
name: wary-util-chat-export
description: Set up and run the bundled local Chrome, Edge, or Brave Native Messaging bridge and CLI (`tools/chat-export/`) to export selected or incremental ChatGPT, Claude, Gemini, Muse, and Antigravity Remote browser conversations (plus generated artifacts) into validated flat JSON ready for `wary admit --kind chat-export`.
---

# Wary browser chat export (`wary-util-chat-export`)

Capture active branches and generated artifacts from signed-in `chatgpt.com`, `claude.ai`, `gemini.google.com`, `muse.ai`, and `antigravity.google.com` tabs into validated flat JSON and companion files, using the bundled local MV3 extension (`<WARY_CHECKOUT>/tools/chat-export/extension/`) and provider-agnostic CLI (`<WARY_CHECKOUT>/tools/chat-export/cli.py`).

> **Working from another workspace (including Claude Code plugin installs):** Resolve `<WARY_KIT>` first (`<WARY_ROOT>/kit/` for wheel/plugin installs, such as `%LOCALAPPDATA%\Wary\kit` on Windows, `~/Library/Application Support/Wary/kit` on macOS, `~/.local/share/wary/kit` on Linux; or the checkout root for source installs) and prefix `tools/chat-export/...` commands with `<WARY_KIT>/`.

## Non-Negotiable Rules

1. **Keep credentials in the browser tab.** The local MV3 extension (`tools/chat-export/extension/manifest.json`) restricts `host_permissions` strictly to `https://chatgpt.com/*`, `https://claude.ai/*`, `https://gemini.google.com/*`, `https://muse.ai/*`, and `https://antigravity.google.com/*`, makes zero external network calls, and never exports cookies or bearer tokens. Never ask the user to paste cookies, tokens, or passwords into a shell or chat.
2. **Require explicit owner approval before enumerating or exporting.** Confirm the target URLs or bulk scope (`--site`, `--incremental`, `--dest`) before starting any export. Do not treat `--dry-run` or `cli.py status` as permission to pull an entire account.
3. **Screen before admitting into Wary Engine.** Ensure `data/screen.txt` is configured (see [`wary-util-onboard`](../wary-util-onboard/SKILL.md#3-populate-confidential-screening-rules-datascreentxt-required-gate)) and run `python -m wary.intake.scrub check` on exported files before running `wary admit --kind chat-export --approve`.
4. **Respect rate limits.** Treat HTTP 429 as a stop and cooldown signal, never something to hammer through.
5. **Optional sites (`muse`, `antigravity`).** `--site all` defaults to `chatgpt`, `claude`, and `gemini` so unattended runs never exit `4` when optional platforms are unused or closed. Pass `--site antigravity` (or `--site all --include-antigravity`) for cloud Antigravity Remote runs (local `rc~` Remote Control sessions are skipped automatically so they never duplicate disk transcripts). `muse.ai` connects its attested-VM gateway only in a visible foreground tab; pass `--site muse` (or `--site all --include-muse`) only when a visible signed-in `muse.ai` tab is open.

## 1. One-Time Setup (Chrome, Edge, or Brave Bridge)

Works from any terminal, AI coding harness, or scheduled task without triggering browser Save As prompts. Chrome, Edge, and Brave intentionally block silent script sideloading of unpacked MV3 extensions, so step 2 requires one manual click in the browser:

1. **Register the local Native Messaging host (`dev.wary.chat_export`) for Chrome, Edge, and Brave:**
   ```sh
   python tools/chat-export/install_bridge.py install --browser all
   ```
   *(Pass `--python /path/to/.venv/python` if you want the native host launcher pinned to a specific virtual environment.)*
2. **Load the unpacked extension in Chrome, Edge, or Brave:**
   - Open `brave://extensions`, `chrome://extensions`, or `edge://extensions`.
   - Turn on **Developer mode**.
   - Click **Load unpacked** and select `tools/chat-export/extension/`.
   - The manifest pins deterministic extension ID `bdaginmdpkmhpbeidkhcjkdonhnemlhk`, so it binds automatically to `dev.wary.chat_export`. On a fresh install, the extension opens its Details page (`chrome://extensions/?id=bdaginmdpkmhpbeidkhcjkdonhnemlhk`) automatically so the user can flip **Allow in Incognito** (Brave: **Allow in Private**, Edge: **Allow in InPrivate**) in one click; the toolbar popup also exposes **Enable in Private / Incognito** whenever disabled.
3. **Verify bridge connectivity and sign-in state** (pass `--site chatgpt|claude|gemini|muse|antigravity` if you only use specific sites; `--site all` checks ChatGPT, Claude, and Gemini together):
   ```sh
   python tools/chat-export/install_bridge.py status
   python tools/chat-export/cli.py status --site <site>
   ```
   - Exit `0`: bridge connected and sites ready.
   - Exit `3`: bridge not connected (open Chrome, Edge, or Brave with the unpacked extension loaded and re-check).
   - Exit `4`: target site is signed out (ask the user to sign in inside Chrome, Edge, or Brave).
   - Exit `5`: stopped cleanly on HTTP 429 (safe to resume later).

## 2. Export Conversations

### Selected chats (by URL)

Auto-resolves titles, streams JSON and companion binaries directly to `<dest>`, and runs `validate.py`:

```sh
python tools/chat-export/cli.py export \
  --url https://chatgpt.com/c/<id> \
  --url https://claude.ai/chat/<id> \
  --url https://gemini.google.com/app/<id> \
  --url https://antigravity.google.com/remote/<uuid> \
  --dest sources/exports/_incoming
```

For a Muse thread (with a visible signed-in `muse.ai` tab open):

```sh
python tools/chat-export/cli.py status --site muse
python tools/chat-export/cli.py export --url https://muse.ai/thread/<uuid> --dest sources/exports/_incoming
```

Pass `--dry-run` to check titles and counts first, `--name <stem>` for a custom filename, or `--relation <label>` to tag `relation`.

### Incremental or whole-account pull

Always run a small canary (`--max-chats 3`, which does not advance the state file) on a fresh account before launching a full pull (pass `--site <site>` for a single platform, or `--site all` if signed into ChatGPT, Claude, and Gemini):

```sh
python tools/chat-export/cli.py bulk \
  --site <site> \
  --dest sources/exports/chat-export-YYYY-MM-DD \
  --inventory data/runs/chat-export-YYYY-MM-DD/inventory.json \
  --max-chats 3
```

Once the canary validates cleanly, remove `--max-chats 3` and add `--incremental --state-file data/runs/chat-export-state.json --prev-runs-dir data/runs --update-state` (when `--state-file` does not exist yet, `--incremental` performs an initial pull and writes the baseline state file):

- Every dated pull belongs in a fresh `chat-export-YYYY-MM-DD` directory; never overwrite an earlier dated folder.
- Stop gracefully at any time with `Ctrl+C` or `python tools/chat-export/cli.py stop`; rerunning the exact command skips already-exported 8-character IDs and resumes cleanly.
- Listing completeness (`complete: true`) is required before diffing vanished chats; a partial listing fails finalization and is never treated as proof of deletion.

### Muse EYI ("Export Your Information") archive converter

Muse's first-party EYI zip flattens all sessions into one `main` channel without session UUIDs or parent links, while carrying workspace files that live pulls omit. Convert it with `muse_eyi.py` and keep converted output outside your live `chat-export-*` folders so messages are never admitted twice alongside live Muse pulls:

```sh
python -I tools/chat-export/muse_eyi.py "PATH_TO_EYI_PACKAGE.zip" --dest sources/muse-export-archive
```

### Manual console fallback (without the extension)

If the user prefers not to install the browser extension, use the standalone single-chat console scripts (`chatgpt.js`, `claude.js`, `gemini.js`, `muse.js`, `antigravity.js`, `bulk.js`) plus `unbundle.py`, `validate.py`, and `finalize.py`, or admit official account exports (`--kind chatgpt-export` / `--kind claude-export`). See [tools/chat-export/README.md](../../tools/chat-export/README.md) for exact commands.

## 3. Screen and Admit into Wary Engine

Run the engagement screen check before admitting any exported conversation:

```sh
python -m wary.intake.scrub check "sources/exports/chat-export-YYYY-MM-DD/chatgpt/no-project/<file>.json"
wary admit --kind chat-export --path "sources/exports/chat-export-YYYY-MM-DD/chatgpt/no-project/<file>.json"
wary admit --kind chat-export --path "sources/exports/chat-export-YYYY-MM-DD/chatgpt/no-project/<file>.json" --approve
```

Keep companion binary files (`<stem>__<filename>`) beside their JSON file so SHA-256 validation remains intact.

## Rate Limits and Limits of Capture

- **ChatGPT pacing:** ChatGPT throttles gapless pulls after roughly 200 chats (`HTTP 429`). Keep conservative pacing (default ~10s with jitter, backing off to 60s+ on 429) and plan large whole-account pulls (~900 chats) as an overnight or multi-day incremental job.
- **Captured:** visible active-branch messages, UTF-8 text attachments/outputs, binary uploads/outputs saved as SHA-256-checked sidecars (`<stem>__<filename>`), ChatGPT Deep Research reports, and Claude compose drafts.
- **Not captured:** reasoning blocks, tool inputs/outputs, ChatGPT canvas documents, project knowledge files, and published-artifact external web pages.
- **Output report:** Report exported file counts, message counts, any `WARN` entries (for example expired sandbox files or abandoned empty chats), listing completeness, and any errors.
