# Audit this device's chat coverage

Run the audit on each device that saves conversations. It compares the current
saved transcripts with local capture and ingestion evidence, without running
extraction, changing approvals or contacting models. It runs offline unless you
request a read-only graph check.

Run `wary schedule audit` on Windows, macOS, or Linux:

```sh
wary schedule audit
wary schedule audit --device laptop --json --output reports/laptop-coverage.json
```

The default source scope comes from the saved recurring configuration.
`--group` selects the projection group whose local evidence is inspected.
Choose a new report filename in an existing directory; the audit does not replace
existing files. Exit code `2` means the report found sources or evidence needing
attention (not an audit crash). An active chat currently being written in the
same IDE will normally appear as `source_unreadable_or_changing` and trigger
exit code `2`; rerun after closing that chat if the warning persists. Exit code
`0` does not establish live fleet or reader coverage beyond
the checks explicitly requested.

## Inspect a device before configuring ingestion

Supply source folders explicitly when recurring ingestion is not configured or
when checking a collection-only device:

```sh
wary schedule audit --source "codex=$HOME/.codex/sessions" --source "claude-code=$HOME/.claude/projects" --device laptop
```

Explicit `--source` options replace the saved source scope for this audit. They
permit reading those folders for the report; they do not approve sources for
ingestion or change the schedule. Use the actual folders used by each client.
An inaccessible or missing source folder needs attention rather than counting
as an empty, fully covered folder.

## Read the result

Coverage follows the exact conversation revision. A transcript changed since
its last capture still needs capture and ingestion of that newer version. An
older successful task does not make that newer version current. Excluded,
partially written, unreadable and otherwise unresolved sources remain visible
so they can be distinguished from successfully processed chats.

Ingestion coverage concerns the source conversation, not how many memories were
extracted. A completed source may correctly yield zero accepted records. A
local committed-projection receipt is recorded evidence; it does not by itself
prove the canonical graph or another device's reader currently contains that
revision. Use `--verify-graph` to read the configured graph and check native
episode IDs/bodies and committed record IDs against the pinned source evidence:

```sh
wary schedule audit --verify-graph
```

This optional check makes no model requests, generates no embeddings and writes
nothing to the graph. An unavailable or mismatched graph remains unverified.

## Compare with the canonical device

On the canonical device, save a graph-verified report:

```sh
wary schedule audit --verify-graph --device canonical --output reports/canonical-coverage.json
```

Copy that report to another device by your chosen transfer method, then compare:

```sh
wary schedule audit --canonical-report reports/canonical-coverage.json
```

The comparison uses exact source/dialogue and accepted-revision identity. A
matching source in the supplied report needs graph-verified evidence before it
can corroborate a canonical merge. A newer local revision is not made current
by an older canonical report. The report's observation time and age describe a
point-in-time check; they do not prove the canonical graph is still current or
that the supplied file came from an authenticated peer. No freshness threshold
is silently assumed.

The audit does not synchronize devices, refresh a local graph or prove another
device's current reader state. Keep each report's device label and observation
time when comparing reports. An old or absent report means the device's current
state is unknown. For accepted-record transfer and canonical graph verification,
follow [Exchange](EXCHANGE.md). Verify availability through the configured reader
separately.

## Limits and report handling

The inspected files establish which saved conversations are present in the
selected folders. They cannot prove that a client saved every conversation or
that an unsaved browser conversation exists. Browser coverage begins with saved
exports; browser sign-in and successful export remain separate checks.

The report contains native identifiers, hashes, counts and stage outcomes, not
conversation bodies, credentials or absolute input paths. Treat it as private
operational data: device labels and source identifiers can still identify work. By default the
audit prints its result. `--json` prints structured output; `--output` explicitly
saves the report at your chosen path. Neither option ingests data or grants
publication permission.

Create the report folder first and choose a new filename for each saved report.
The audit refuses to overwrite an existing file. Exit code `2` means coverage
needs attention; the report identifies the stage. A graph check verifies native
episode content/provenance and committed record IDs, rather than revalidating
every extracted statement against the accepted artifact.
