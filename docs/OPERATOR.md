# Operating Wary Engine

[Installation guide](INSTALL.md) · [Agent-assisted setup](INSTALL-AGENT.md) · [Architecture](ARCHITECTURE.md) · [Versioning](VERSIONING.md)

## Common workflows

| Task | Start here | Check the result |
| --- | --- | --- |
| First installation | [Install Wary](INSTALL.md) · [Installation and client reference](#installation-and-client-reference) | Relevant recall + unrelated quiet control in a fresh client session |
| Resume work or check a remembered claim | [Read a sourced brief](#read-a-sourced-brief) | Open a cited episode to check the original passage |
| Locate retained source copies | [Inspect a source footprint](#inspect-a-source-footprint) | Check findings and any stores marked unknown |
| Refresh an approved source | [Refresh and check coverage](#refresh-and-check-coverage) | Same native identity, new byte approval, receipts and source readback |
| Keep sessions current automatically | [Scheduled session ingestion](#scheduled-session-ingestion) | Approved folders, resolved route and limits, completed run and source readback |
| Check this device's saved chat coverage | [Audit per-device coverage](#audit-per-device-coverage) | Current native revisions compared with local capture and ingestion evidence |
| Share a budget with the reader | [Share an API budget with the reader](#share-an-api-budget-with-the-reader) | Shared ledger path, reservation settlement, and trace scope |
| Reconcile a changed decision | [Published evidence and correction](#published-evidence-and-correction) | Reviewed pair, changed/remains, current and historical reads |
| Back up or recover | [Checkpoint and recover](#checkpoint-and-recover) | Scratch parity and source/registry consistency |
| Export an inspection bundle | [Export OKF or Markdown](#export-okf-or-markdown) | One-way read-only export; human-edited files guarded by SHA-256 |
| Remove a source from active use | [Withdraw a source](#withdraw-a-source-from-active-use) | New group excludes the source; retained copies accounted for |
| Audit retention | [Track retained copies](#track-retained-copies) | Data, receipts, snapshots, and external provider copies considered |

Use the same Neo4j database and group for ingest, MCP, and the hook. Keep credentials and state in a trusted user's private directory. Run relative-path commands from the state root with the installed environment active.

## Read a sourced brief

With `wary serve` running, ask your connected agent for a handoff on a named project, or read it directly:

```console
wary brief handoff --project "Lantern Seed Library"
wary brief handoff --project "Lantern Seed Library" --from-client "Claude Code"
```

The handoff groups settled work, open items and uncertain status. It gives the speaker, work owner where recorded, and a source passage. A status update with no recorded completion state appears under “State unknown,” where you can read the speaker's words. The client filter uses recorded provenance. A source with unknown client can appear in the unfiltered handoff.

| Question | Command | What to look for |
| --- | --- | --- |
| What do I keep correcting? | `wary brief corrections` | Owner passages on the same recorded subject in distinct conversations. Read both before deciding whether the same mistake recurred. |
| What changed in this decision? | `wary brief changes` | Reviewed links between earlier and later records, with each available source. Decisions with no reviewed link appear separately. |
| Did I actually agree to this? | `wary brief proposals` | The proposer and the owner's separately sourced response. Acceptance, rejection or deferral requires reviewed owner evidence. |
| Which work did I want more of? | `wary brief wins` | The identified subject and the owner's words. A cited assistant passage gives the work itself when available. |

Each command accepts `--project`, `--limit` and `--json`. Omit the project to use the configured group. The JSON includes evidence, episode IDs and scan coverage. A partial scan gives the next record offset. Counts and comparisons apply within the scan. Empty results can mean that the admitted material lacks qualifying records or verified sources.

In any client connected to the reader, call `inspect_graph` with `view="brief_handoff"`, `"brief_corrections"`, `"brief_changes"`, `"brief_proposals"` or `"brief_wins"`. Pass the project in `focus`. Handoffs also accept `source_client`. Use `get_source_episodes` with a returned episode UUID to read the passage in context. These reports read the existing graph. They require no new extraction or model calls.

## Inspect a source footprint

Run `wary brief footprint --ref REF` with the exact admission reference shown by `wary admit`. It also works with a retained withdrawal entry. The report traces admission, preparation and run receipts, and verifiable references in local backups and casebooks. Findings distinguish a matching reference, a receipt associated with a file, and bytes matching the admitted source.

Use `--run PATH`, `--backup PATH`, `--snapshot FILE` or `--export FILE` to check additional named artifacts, and `--json` for the evidence and unchecked locations. Review [retained copies](#track-retained-copies) for the live graph, previous client sessions, provider retention and copies outside those locations. Withdrawal and group cutover are separate operations.

## Authorize a durable group

Names beginning with `wary-dev-` are reserved for disposable runs and write without extra approval. Durable groups (including the default `wary-memory` written by `wary setup --init`) fail closed until explicitly authorized by the owner.

Run the CLI authorization command after confirming `owner.name` and `owner.slug` in `config/wary.yaml`:

```console
wary setup --authorize-group wary-memory
```

Omit the group name to authorize `graphiti.group_id` from `config/wary.yaml`, or pass `--approval-words "..."` to record a custom authorization phrase. The command validates the group name and writes the approval atomically into `data/state/destinations.json` under the state root (`durable` entries each carry `group`, `approved_by`, `date`, and `words`). Check current authorization state anytime with `wary setup --status --json`. Pass the intended `--group` and `--registry` (for example `data/state/identity`) on every ingest and ensure the reader (`config/wary.yaml`) serves the same database and group.

## Refresh and check coverage

**Intent:** Re-process changed, approved source bytes while preserving the source's native identity and the existing run's budget/accounting history. A refreshed transcript is a new source revision, not implicit permission to re-ingest every file in a folder.

For automatic folder discovery, approve the separate recurring policy below. A one-file admission remains approval of that file's exact bytes.

Projection checkpoints under `data/state/record-projection/GROUP/` belong to one Neo4j host, port and database name. If the target changes, use the original destination, a fresh group or a separate state root. For an older checkpoint, resume the original completed run or let Wary check its recorded revisions against the graph. If neither establishes the match, use a verified backup or rebuild into a fresh group. When replacing a database at the same address, restore its matching state or start fresh. The address alone cannot distinguish the replacement.

1. Take a stable snapshot of the source file you intend to refresh. Preview it with the same `wary admit --kind`, `--path` and, where needed, `--ref` or `--conversation-id` from installation. Compare the native identity, selected conversation, message count and SHA-256 with the intended source. Repeat with `--approve` only when you authorize those exact bytes. A changed archive also needs approval when the selected conversation within it is unchanged. Keep one enrolled reference per native conversation. If an overlapping export is refused, review the existing entry before proceeding.
2. Run the installation guide's bounded `wary ingest` command for that exact `--ref`, using the same group, registry and destination. Use a fresh run directory for a newly approved revision. To resume an interrupted attempt, keep its original `--run` directory and the same inputs. Supply the approved call and dollar caps explicitly. `--manual-review` makes the governing and principles stages wait for their `review-edits.json` files. Inspect any other layers you intend to treat as owner-reviewed.
3. Run `wary preflight --status --run RUN` for the offline operator summary. Open `RUN/status.json` for the per-source outcomes and the review queue at `data/state/review-queue/queue.jsonl` (override `WARY_REVIEW_QUEUE`) for items needing action. Read a newly published claim and its source episode through MCP in the designated group. Track confirmed coverage by native source reference and approved revision. A source can be screened, waiting for review, partly covered, or available as source evidence without a structured record. Record and source counts measure different things.
4. Check `RUN/budget.jsonl`, `RUN/model-receipts.jsonl`, and `RUN/budget.jsonl.reservations.json` before retrying a failed or interrupted request. Stop the writer before reconciling abandoned reservations. Run `python -m wary.extract.concurrent_budget reconcile --ledger RUN/budget.jsonl --by OWNER --why REASON` when the operator has reviewed the interruption. A reconciled uncertain request keeps its reserved cost ceiling and call because the provider may have billed it. Preserve checkpoints, ledgers and reservations on resume.

`--dry-run` estimates the prepared governing and principles requests. Standing, open, embedding and optional identity calls can add work. Inspect the routes for text calls, embeddings and reranking separately. `--profile local --provider local` keeps extraction on the local route. Choosing `--profile local --provider openai` explicitly permits a mixed run, with OpenAI text inference and local graph embeddings. Authorize the applicable calls, cost and wait before dispatch. The ingest call and dollar caps apply to its ledger, including in-flight reservations. For OpenAI text calls, `config/wary.yaml.example` sets `service_tier: standard` by default (which works across both Flex-capable `gpt-6.1-terra` / `gpt-6-luna` and legacy non-Flex models such as `gpt-4.1`); omitting `service_tier` from YAML (or setting `service_tier: flex`) uses discounted Flex tier where supported, where `WARY_FLEX_WAIT_HOURS` sets the capacity retry window (default 12 hours per request) and full-price standard tier requires both `WARY_SERVICE_TIER=standard` and `WARY_ALLOW_STANDARD_TIER=1`. A financial cap gives no guarantee about elapsed time.

An `accepted.json` artifact may result from automated eligibility and exact quote checks. A verified quote establishes a source match. Treat a record as owner-reviewed only where a human review is recorded. Preserve both the approved source revision and its matching artifact and review files.

A source can finish with entries in `held_for_review` in its ingest status. For example, a proposed claim may resolve to the same graph entity at both ends. Its native turn remains available as source evidence. The review queue retains the proposed record, its citation and any dependent claim held with it. Reuse the original run directory to resume an interrupted projection.

## Audit per-device coverage

Run `wary schedule audit` from the installed private state environment on Windows, macOS, or Linux. It inspects the saved recurring source folders without capture, extraction, graph writes or schedule changes. Explicit `--source KIND=FOLDER` options inspect that scope instead, including before ingestion is configured. Use `--group` for the projection group, `--device` for a report label, and `--json --output PATH` to print and save structured metadata.

The report compares exact saved revisions and distinguishes missing or changed capture from recorded ingestion evidence. Zero extracted records does not imply a missing source. Add `--verify-graph` for read-only source/record checks against the configured graph. A saved graph-verified report from the canonical device can be compared with `--canonical-report PATH`; report age and exact revision identity remain explicit. Offline evidence does not establish a current canonical merge or reader result. See [Coverage](COVERAGE.md) for the logging, browser-export and cross-device limits, and [Exchange](EXCHANGE.md) for transfer and graph readback.

## Scheduled session ingestion

Scheduled runs finish ingestion, create a fresh backup of the same graph and identity registry,
then run up to eight guarded reconciliation packets. The daily call and dollar allowance covers
both ingestion and reconciliation. `source-result.json` records source completion separately;
`follow-on.json` retains backup and reconciliation attempts. A deferred or failed follow-on keeps
the inventory pending even when ingestion succeeded. Retrying reuses the completed source work
and preserves its original responses and charges. A run is complete only after the required
follow-on stages complete; source retrieval is a separate consumer check.

Use `wary schedule` to keep all conversations in approved source folders current. This records standing permission for future sessions and future byte versions within those folders. Each run still screens and pins the exact version it uses. Withdrawn sources remain excluded. The simple V1 extraction lenses, identity checks and projection path are the same as for a manual ingest.

First verify a single import and configure your private screening rules locally via `wary setup --screen` (or edit `data/screen.txt` directly; `wary schedule configure --approve`, `wary schedule run`, and `wary schedule browser-pull` fail closed until active rules are configured or you explicitly confirm `policy: no-confidential-rules` in `data/screen.txt`). Preview a recurring policy from the same state root. Substitute your actual session folders and existing graph target and registry:

```console
wary schedule configure --source "codex=<HOME>/.codex/sessions" --source "claude-code=<HOME>/.claude/projects" --profile local --group wary-memory --neo4j-uri bolt://127.0.0.1:19187 --neo4j-database neo4j --registry data/state/identity --dollars 0 --calls 80
```

By default `wary schedule configure` bounds capture to a 30-day rolling monthly window (`--lookback-days 30`) and at most 20 new/changed sources per nightly run (`--max-sources 20`) so a fresh installation does not trigger an unbounded multi-year backfill. Pass `--since YYYY-MM-DD` or `--all-history` only when you explicitly want older history. Review the folders, provider route, destination and daily ingestion allowance. Repeat the command with `--approve` to save the policy. Set `--provider` only when you intend to override the configured extractor. For API inference use `--profile api` and your authorized daily dollar limit. Zero API dollars is appropriate for local or signed-in account extraction; the daily call limit still applies. Durable groups require the [separate destination authorization](#authorize-a-durable-group).

```console
wary schedule status
wary schedule run --dry-run
wary schedule run
```

A run freezes its source inventory and snapshots before extraction. An interrupted run resumes that inventory and its existing stage checkpoints and accounting before capturing later revisions. Check the reported run result, pending or refused sources, and budget; read a newly published episode through the normal reader. Unchanged sources should require no new extraction.

`--dollars` and `--calls` authorize one ingestion allowance per local calendar date, shared by all scheduled or immediate recurring inventories started that date. Retrying or starting a fresh inventory on the same date does not refill it. If an unfinished run exhausts the allowance, the next local date supplies the next approved allowance and resumes its frozen inventory, preserving completed extraction, spending history and uncertain in-flight reservations. You do not need to abandon completed work to let tomorrow's schedule continue.

Open request reservations after an interruption still require the [reviewed budget reconciliation](#refresh-and-check-coverage) before an allowance can increase. A new date does not erase an uncertain charge or grant permission to repeat an in-flight request.

For an intentional reset of pending work, `wary schedule abandon --approve` archives its checkpoint while retaining its evidence. It does not replenish the current date's allowance. Inspect completed and pending source outcomes first: a new inventory may need fresh extraction of unfinished sources.

For browser conversations, first install the [bundled browser bridge and extension](../tools/chat-export/README.md). Add `--browser-site chatgpt`, `--browser-site claude` or `--browser-site gemini` for accounts in normal browser windows. Use the separate `--private-browser-site` option for an account in a private/incognito window. Both accept repeated sites; pass both options for the same site when you use two accounts. Set `--exporter` to the bundled `tools/chat-export/cli.py`. Normal and private pulls use separate output folders and account-bound checkpoints; one account's progress does not advance the other account's cutoff. Exported conversations enter the same screening and ingestion pipeline as native sessions.

The signed-in browser and extension must be available when a pull runs. Permit the extension in private/incognito windows when using that route. Closing the last private window ends its login; reopen the intended account and sign in before running `wary schedule browser-pull`. Unattended `wary schedule run` skips direct private-window pulls so closed overnight incognito windows do not block scheduled ingestion, and automatically ingests any saved exports produced by `browser-pull`. A normal browser access, account mismatch, sign-in or rate-limit failure is reported rather than treated as a successful pull. Missing private access does not silently select the normal account.

To run recurring capture automatically every night, register the OS scheduler task with one command:

```console
wary schedule autostart
```

`wary schedule autostart` configures the host scheduler automatically (user-scoped non-admin Windows Scheduled Task running `conhost.exe --headless` with battery and wake catch-up enabled, macOS `launchd` user agent, or Linux `systemd --user` timer; pass `--time HH:MM` to change the default `02:00` local run time or `--disable` to remove it). On custom environments you can also invoke `wary schedule run` directly from your own scheduler using the same installed interpreter, private state root, configuration, credentials, and model services.

The scheduled task must be able to reach Neo4j and the selected inference services. Verify a completed scheduled run and source readback after enabling it.

## Share an API budget with the reader

To give ingestion and subsequent recall one allowance, configure both the reader process and the client process that launches the hook with `WARY_CONCURRENT_BUDGET=1`, `WARY_LEDGER` set to the absolute path of the ingest run's `budget.jsonl`, and `WARY_BUDGET_DOLLARS` and `WARY_BUDGET_CALLS` set to the same limits as the ingest command. Query embeddings, candidate classifications and the hosted hook selector reserve against that allowance before dispatch. The same ledger must retain its original limits. For a separate recall allowance, give both processes a different absolute ledger path, for example `data/runs/readback/budget.jsonl` resolved against your state directory, and set identical limits in both, such as $0.20 and 40 calls. Put these settings in the private environment used by both processes before starting the reader and client. The shipped OpenAI relevance classifier requests one output token at its default service tier. Extraction has its own tier setting. An unknown charge retains its reservation ceiling.

For a private trace of exact embedding and classifier requests and responses, run `python -m wary.extract.api_transport start` from the checkout. Give both writer and reader the returned ID in `WARY_API_TRACE_RUN` (or point `WARY_API_TRACE_RECEIPTS` at a JSONL receipt path) with the shared ledger settings above. After both have stopped, run `python -m wary.extract.api_transport finish RUN_ID`. Review any incomplete calls and apply your retention policy to the trace under `data/state/api-traces/`. Its contents can include queries, passages, vectors and provider responses.

## Published evidence and correction

**Intent:** Make changes in standing explicit without destroying their earlier state. A retrieval hit establishes neither adoption nor current applicability. Review both sides of a proposed transition before publishing it.

Use a source citation to inspect who said what and when. In `search_claims`, `before` is a strict source-time cutoff over the eligible published records. By default the search selects revisions that are current today. Set `history=true` to include retained noncurrent revisions. To see a reviewed transition, inspect the linked earlier and later evidence and its recorded correction. The cutoff by itself cannot reconstruct the set of beliefs served at a past instant.

Pass `project` to search within one published project or topic UUID, or use text to match part of a published project's or topic's name or alias. Check `retrieval.project_scope` for the resolved scope. Claims qualify through a project endpoint or their own project annotation. An unresolved scope returns zero claims. Omit `project` to search the whole configured group. Set `WARY_PROJECT_SCOPE=off` before starting the reader to disable scoped requests.

Unscoped claim searches default to the legacy search strategy. Operators comparing broad claim search can set `WARY_CLAIM_SEARCH=canonical` before starting the reader. That strategy uses the claim vector index when it is online. `WARY_CLAIM_INDEX=off` keeps canonical search on an exact scan. Scoped searches already use exact project-filtered candidates.

Use `get_node_links(include_incoming_members=true)` to navigate incoming project memberships. Verify a claim's own scope and source before applying it to the project.

For a separately reviewed currency change, run `wary currency select --group GROUP --run RUN`. If you authorize a model judgment, run `wary currency judge --run RUN --dollars DOLLARS --calls CALLS`. Then run `wary currency review --run RUN` and inspect `review.md` and `review.json`. Open both sets of pinned evidence. Resolve a missing or stale family by reselecting and reviewing again. Preserve the family pins when you copy `review.json` to `reviewed.json`, record `reviewed_by` and choose `replaces`, `refines`, `suspends`, `hold` or `none`. A change needs `changed`, and a refinement also needs `remains`.

Run `wary currency apply --group GROUP --run RUN` only after review. Check the reported status, the applied pair and the current and historical reads. Exit status 2 means a hold that needs action, even when other pairs applied. Use `wary currency undo --group GROUP --run RUN --pair PAIR_ID` to reverse the approved pair when its recorded preconditions still hold. Read both sides again to verify the change.

## Checkpoint and recover

**Intent:** Prove a backup can be restored before using it as the basis of a destructive recovery. A matching checksum and a successful process exit are weaker than source-linked, scratch-group parity.

Pause all writers to the intended group and verify the resolved Neo4j database. Back up to a trusted private directory, using the exact registry configured for the writer. The default backup location is `data/backups/`. In the commands below, replace the names and paths with your own. `SCRATCH_GROUP` must be a new empty `wary-dev-*` group. Use a separate, empty scratch identity registry.

```text
python -m wary.graph.backup backup GROUP BACKUP_DIR --registry ACTIVE_REGISTRY
python -m wary.graph.backup restore BACKUP_DIR SCRATCH_GROUP --registry SCRATCH_REGISTRY
python -m wary.graph.backup verify BACKUP_DIR SCRATCH_GROUP --registry SCRATCH_REGISTRY
```

If an ingest used `--run` outside the state root’s `data` directory, pass that same `--run DIRECTORY` to the backup command. Repeat it for each external run. Backup checks each accepted artifact against its projected revision digest.

Check `parity: true`, matching graph counts and record state, no property or state-file differences, and feedback references that still resolve. Exit status 2 means parity failed. Read a known fact and its evidence from the scratch group. Keep the matching admission manifest and original source bytes alongside the checkpoint under the same access controls. Only restore backups of known origin. A checksum establishes integrity against its accompanying manifest.

Prefer recovery into a fresh group. For a deliberate reset of a durable group, first run `wary reset-group GROUP --confirm GROUP --backup BACKUP_DIR --registry ACTIVE_REGISTRY` to inspect the plan. The backup must match the target database and group and be within the last hour. Use a scratch-verified checkpoint taken while the writer is paused. Add `--apply` only after confirming the whole-group reset and archive scope.

## Export OKF or Markdown

Run `wary export --out DIR --format okf` (or `--format markdown`) to write a one-way, read-only inspection bundle from the configured Neo4j group (`wary/recall/okf_export.py`). Exports apply the same publication, supersession, and `group_id` filters as read-only MCP, protect human-edited target files via SHA-256 manifest checks, and never write back to Neo4j. Add `--include-local-paths` only when you explicitly want local filesystem paths included in the exported notes.

## Withdraw a source from active use

**Intent:** Withdrawal stops future normal admission/selection and requires a fresh active group that excludes old projections. It does not retroactively erase every copy, provider record, client transcript, or prior backup. Do not describe it as secure deletion.

1. Pause refresh and take a private checkpoint if authorized to retain the material for recovery. Preview `wary admit --withdraw --ref REF` and repeat with `--approve` after confirming the native source. This marks the admission withdrawn and excludes it from normal selection and replay. Keep the withdrawal entry.
2. A prior projection remains readable in its old group. Take that group out of service immediately. Rebuild a fresh group from the remaining approved source references with a separate identity registry. Use source-bound artifacts only when they still validate against those sources. Treat the old group and any checkpoint as retained copies.
3. Confirm that an exact episode lookup and a natural question no longer retrieve the withdrawn source in the new group and that replay selection refuses the withdrawn reference. Confirm a second approved source still answers with its evidence. Switch the reader and hook over together, and account for any local copies still in client sessions or receipts. `wary hook forget` clears hook bindings.

## Track retained copies

**Intent:** Follow data beyond the graph. An ignored `.env`, run artifact, casebook, or private backup can still contain sensitive evidence; local-first does not mean one copy or zero disclosure.

When a selection returns memory, you can rate it for local evaluation via CLI with `wary hook feedback SESSION TIMESTAMP helped|none-helped|no-memory` (using the session ID and receipt trace timestamp). Use `none-helped` when the supplied material missed, including when you remember that a better source exists. Use `no-memory` when the task itself called for none. Feedback is an append-only local history under `feedback/SESSION/` in the hook-state directory. A later rating for the same receipt updates the owner's judgment for that turn. Rating a turn does not alter the source, graph or current ranking. Feedback can outlive a receipt that expires or is purged.

Decide who can access each copy and when to expire it. Keep local data and credentials outside tracked files, including any paths you choose outside the checkout. Ignoring a path or deleting it from the current tree leaves earlier Git commits intact. If a copy was ever committed, account for the repository history and any clones or published copies.

| Copy | Where to account for it |
| --- | --- |
| Native transcripts and exports | Original harness folders, admitted snapshots and copies in the owner's export location. The manifest at `data/state/personal-sources.json` records source paths, identity and approval or withdrawal. |
| Graph and writer state | Neo4j data and database backups, the configured identity registry, `data/state/record-projection/`, and the other state and review files in `data/state/`. |
| Prepared evidence and model I/O | The selected run directory (usually under `data/runs/`), local `model-receipts.jsonl` logs, and data sent to model providers under their own retention terms. |
| Recall and casebooks | Native client transcripts, hook state and receipts under `data/state/memory/` or `WARY_MEMORY_DIR`, and casebooks under `data/state/casebook/` or the selected output path. Inspect casebook exports locally for the evidence and metadata they contain before sharing. |
| Recovery copies | `data/backups/`, custom backup destinations, scratch restores and reset archives under `data/state/archives/`. Withdrawal applies to active admission and reading after cutover. These copies and remote provider records have their own retention. |

Fresh `wary connect --register-hook` installs enable readable Markdown receipts with 14-day automatic expiry (`diagnostics.receipt_context: true`, `diagnostics.retention_days: 14`) while keeping the sibling `.json` trace minimal and prompt-free. Remove `diagnostics.receipt_context` (or set it to `false`) in the hook's local `settings.json` for metadata-only status receipts, or set `diagnostics.full` to `true` (with a positive `diagnostics.retention_days`) to keep prompts, candidates and other diagnostic details in the `.json` trace too. Expiry is checked during hook activity for receipts written with retention enabled. An observed session can retain raw events when full diagnostics are on, even while injection is off. Use `wary hook purge SESSION` to count the files eligible for session-scoped removal, then add `--confirm` to remove them. `wary hook status` reports `operator_status.last_context_prepared` when available. Check actual delivery in the native chat.

## Use Wary from your phone or another device

**Intent:** Let the user reach their local Wary memory away from their desk without ever exposing Wary's database or MCP ports to the public internet.

1. **Keep Wary loopback-only (non-negotiable):** Wary's read-only MCP server (`127.0.0.1:18090`) and local Neo4j (`127.0.0.1:19187`) stay bound to loopback. Never bind them to `0.0.0.0`, forward those ports on a router, or place them on the public internet.
2. **Route through the host computer's AI client:** Phone access works by connecting back to an AI session running **on the Wary computer**, which reads from Wary's local hooks and read-only MCP as usual. Check `wary setup --status --json` first to see which clients are already installed, then walk the user through the matching path:
   - **Claude Code:** Use Claude Code's built-in remote / mobile session control, or SSH from a phone terminal app over a private overlay network (such as Tailscale) into the Wary computer and run `claude`.
   - **ChatGPT / Codex:** Use the ChatGPT mobile app's built-in remote/Codex workspace connection back to the Wary computer, or SSH over a private overlay network (such as Tailscale) and run `codex`.
   - **Google Antigravity, VS Code, Cursor, or Windsurf:** Connect through the IDE's built-in remote tunnel or SSH workflow back to the host computer where Wary runs.
3. **Verify host readiness with the user:**
   - Confirm `wary database autostart` is enabled and `http://127.0.0.1:18090/health` returns `healthy`.
   - Explain that the Wary computer needs to stay powered on and awake while connecting remotely (help adjust OS sleep settings if requested).
   - Recommend the client's built-in remote access or a private mesh VPN (such as Tailscale) rather than opening router port `22` to the internet.
   - On corporate or employer-managed machines, stop for IT approval before configuring remote access or VPN software.

## Installation and client reference

Details moved out of the front-door `README.md` so Day-1 setup stays concise:

- **Installing from PyPI, ZIP, or a bare clone:** Install the prebuilt wheel from PyPI (`wary-engine[local]`) or from `dist/` inside the release ZIP. Source installs (`pip install .`) and `pip install git+https://...` also stage the root docs, PDFs, and skills into `wary._kit` via `setup.py`. Upgrading from `alpha.47` or earlier? Uninstall the old `wary` distribution first (`python -m pip uninstall -y wary`).
- **Windows PowerShell & OS keychains:** Prefix quoted executables with `&` in PowerShell, as shown in [INSTALL-AGENT.md](INSTALL-AGENT.md#install-python-packages). Windows Credential Manager and macOS Keychain work natively out of the box; on Linux add `,keychain` inside `[local]` for `keyring` OS keychain support. Use `wary setup --secrets --window --key NEO4J_PASSWORD` (or provider key names) to store secrets in your OS credential vault instead of plaintext `.env`.
- **Fresh `group_id` default vs. disposable trials:** `wary setup --init` writes `group_id: wary-memory` into freshly initialized `config/wary.yaml`. Writing to durable groups fails closed until authorized with `wary setup --authorize-group wary-memory` (which records owner approval in `data/state/destinations.json`); pass `--group wary-dev-walkthrough` only if you want an isolated disposable trial.
- **Multi-client skill & MCP topology:** `wary setup --status --json` discovers GPU hardware, Neo4j, installed clients, seat sign-in status, and device-aware model defaults. `wary setup --init --install-skills` populates `~/.agents/skills/` with the seven global skills (loaded directly by Copilot, Cursor, and Gemini CLI, alongside native links for Codex, Windsurf, Antigravity, and non-plugin Claude; Claude's `wary@wary` plugin removes only `~/.claude/skills/` duplicates without touching `~/.agents/skills/`) and adds `wary` to user `PATH`. Pass `--client all` on multi-client machines. `wary connect --register-hook` wires loopback read-only MCP (including automated Copilot, Cursor, and Windsurf configs), enables read-only auto-approval trust where supported (Claude Code, Codex, and Gemini CLI), registers turn-time recall hooks (Claude Code, Codex, and Gemini CLI `BeforeAgent`; Antigravity uses `wary hook antigravity`), and turns on all-chat recall by default.
- **Inference & embedding routes:**
  - **Local GPU workstation ([benchmarks](BENCHMARKS.md)):** `$0.00` API spend over a loopback LLM (`:18082`, Ollama `:11434`, LM Studio `:1234`, or `llama-server` `:8080`, auto-discovered by `wary setup --status` / `--probe-local` and seeded into `config/wary.yaml` on `wary setup --init`), local Nomic embeddings (`:18081` with `POST /tokenize`, or CPU ONNX), and CPU MiniLM ONNX reranking under cooperative GPU leasing (`wary/extract/gpu.py`). When a capable GPU (such as Apple Silicon) is present without a local LLM server running yet, `wary setup --init` defaults to your signed-in harness + CPU ONNX so Wary works immediately at `$0`. ([Local setup](INSTALL-AGENT.md#configure-local-inference))
  - **No GPU / zero-API laptop:** run `wary setup --download-cpu-onnx` for in-process CPU ONNX Nomic embeddings (`embedder.local.backend: onnx`, no `llama-server` daemon), paired automatically with signed-in `claude-seat` (Claude Sonnet extraction + Haiku hook judge) on Claude-only laptops or `codex-seat` extraction + `claude-seat` Haiku judging when both harnesses are installed.
  - **Hosted API / BYOM:** configure any OpenAI-compatible provider (OpenAI, OpenRouter, LiteLLM, or a remote Ollama/vLLM endpoint) with endpoint-scoped credentials, hard ingest spend/call caps, and optional shared-ledger recall budgets. ([Hosted setup](INSTALL-AGENT.md#use-openai-with-a-personal-graph) · [budgets](#share-an-api-budget-with-the-reader))
- **Initial screening, reader startup, & A/B checks:** Let your onboarding agent build and explain `data/screen.txt` (or use `wary setup --screen` as an optional terminal fallback). On Windows, registering `wary database autostart` takes effect at next sign-in, so also start `wary serve --config "<WARY_ROOT>/config/wary.yaml" --transport http --host 127.0.0.1 --port 18090` during your first session so `wary connect` verifies `reader=reachable` immediately. Compare `wary hook off` vs. `wary hook on` for a clean before/after recall check, and run `pytest` (`pip install -e ".[dev]"`) for the offline contract suite.

## Verify an installation

Test one decision from an approved conversation. Ask a relevant question in fresh chats with memory off and on, compare the first replies with the source, then use an unrelated question to check that the hook stays quiet. Record the revision, route, spend and wait time with the results. [First-recall walkthrough](INSTALL-AGENT.md#verify-a-fresh-chat)

When validating maintenance on a disposable graph, rerun unchanged dialogue and check for zero new inference. Append a real turn, approve the new bytes and verify coverage. Interrupt and resume a bounded run, checking the ledger for unresolved reservations. For a correction, read the current and historical evidence before and after applying and undoing it. For recovery, verify a scratch restore against its backup. For withdrawal, verify both the removed source and a surviving source, then account for retained copies. The sections above give the commands and expected results.
