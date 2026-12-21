# Memory across machines

Each extraction machine can extract and use memory locally. One canonical machine
receives those accepted extraction artifacts, verifies their source evidence,
and projects them through the records writer. Other machines can then receive a
canonical native graph snapshot, reusing extraction and preserving graph identities.

The commands below are explicit operator actions. Transfer the completed private
directories over your chosen private medium. They contain conversations and
memory; keep them on private storage. Transfers use your chosen medium rather
than a network sync service. A collection-only machine can export chat files
and transfer them privately for [admission and extraction](INSTALL-AGENT.md#screen-and-admit-one-source) on
an extraction machine.

Use `wary exchange` from the installed Wary virtual environment on Windows, macOS, or Linux.

## Send an accepted extraction

On the machine where extraction ran, identify the combined `accepted.json` and
the exact native source file matching its source pin. A historical extraction
needs its frozen original bytes, rather than a conversation file that has since
grown. Preserve all earlier incremental artifacts needed since the last canonical
snapshot; send/import those in order.

```text
wary exchange export --accepted RUN/combined/SOURCE/accepted.json --source SOURCE_FILE --kind codex --machine laptop --out EXCHANGE/BUNDLE
```

Use the original source kind (`codex`, `claude-code`, `antigravity`,
`gemini-cli`, `chat-export`, `chatgpt-export`, or `claude-export`). Selected
conversations within official export files also take `--conversation-id`.
`--screen-path` selects an explicit local screening list; otherwise the configured
screen list applies. Both source bytes and copied witnesses are screened before
leaving the machine and again at import. Flagged material is held, never silently
omitted or rewritten. Legacy artifacts require their original sibling stage
witnesses; modern source pins travel unchanged in the accepted artifact.

The immutable bundle preserves the accepted artifact's revision digest, native
source IDs, timestamps, evidence, and entity references. It does not carry peer
projection checkpoints, identity judgments, database changes, credentials, or
local curation changes.

Both installations must use the same configured owner name, owner role, and
record schema prefix. A mismatch is held rather than silently relabeling the
author of existing records.

## Project on the canonical machine

Use the configured canonical installation and its existing identity registry.
First preview, then apply:

```text
wary exchange import --bundle EXCHANGE/BUNDLE --group YOUR_GROUP --registry IDENTITY_DIRECTORY
wary exchange import --bundle EXCHANGE/BUNDLE --group YOUR_GROUP --registry IDENTITY_DIRECTORY --apply
```

The default profile is `local`. For hosted embeddings, add `--profile api` and
`--ledger BUDGET_FILE --dollars LIMIT --calls LIMIT`. These caps cover projection
embedding requests, with no extraction requests. The target group must already
be an approved durable destination or an explicitly disposable development group.

Preview verifies the package, contract/evidence, owner/schema, and local checkpoint
and admission conflicts. Apply also checks the actual graph, holds the normal
group writer lock, copies the bundle to durable private source storage, calls the
existing admission command, and calls the records projector. That writer performs
its normal source-pin, identity, entity-binding, graphability, destination, and
commit/readback checks. Private admission/projection logs and the import receipt
stay beside the retained artifact. A failed attempt can resume from the same bundle.

An already committed artifact is acknowledged only after checking its actual
committed graph records, original episode bodies, target binding, and identity
assignment. It is not replayed, so an older transferred revision cannot reactivate
historical standing. Re-exporting an unchanged artifact is harmless.

Competing full extractions, edited/older conversations, overlapping increments,
missing incremental prefixes, unresolved identity decisions, stale entity
bindings, and incomplete competing projections are held for canonical
reconciliation. They never fall back to re-extraction. Existing canonical currency
and curation workflows remain responsible for relationships between claims.

## Refresh the other primary

The snapshot operations use Neo4j's native dump/load commands, preserving graph
UUIDs so later extraction references still point at the same entities. Compatible
Neo4j installations and the exact same embedding identity are required. Machine
credentials, inference endpoints, and account configuration remain local.

1. Import all local accepted revisions on the canonical machine.
2. Hold canonical writers, capture an offline native dump using the existing
   native maintenance procedure, restart Neo4j with writers still held, and
   package the dump with matching projection, identity, and ingestion state:

   ```text
   wary exchange snapshot-export --dump CAPTURE/neo4j.dump --capture-receipt CAPTURE/receipt.json --projection PROJECTION_GROUP_DIRECTORY --registry IDENTITY_DIRECTORY --ingestion INGESTION_DIRECTORY --group YOUR_GROUP --out EXCHANGE/SNAPSHOT --writers-held
   ```

   `--writers-held` is an operator attestation across dump and state capture.
   The exporter verifies hashes and target bindings, checks committed revisions,
   and captures a graph witness for subsequent evidence readback. Release the
   writer hold after export. The original dump/state and the packaged snapshot
   must represent the same boundary.

   For a standalone installation, Neo4j's offline command is
   `neo4j-admin database dump neo4j --to-path=CAPTURE`. Set `NEO4J_HOME` and
   `NEO4J_CONF` to that installation's exact home and configuration. Its capture
   receipt is JSON containing `bytes` (the dump's byte length) and `sha256` (its
   complete SHA-256 digest). Existing native capture tooling can produce it;
   it does not contain credentials. Verify the source instance and keep writers
   held through the subsequent online witness and state copy.
3. Run the snapshot consumer preflight while its graph is online. Then stop its
   reader, writers and Neo4j. Native refresh replaces a whole database; the
   preflight protects its other graph groups as well:

   ```text
   wary exchange snapshot-preflight-consumer EXCHANGE/SNAPSHOT --neo4j-home NEO4J_HOME --projection PROJECTION_GROUP_DIRECTORY --registry IDENTITY_DIRECTORY --ingestion INGESTION_DIRECTORY --receipt PREFLIGHT_FILE --writers-held
   ```

   If the installation uses a separate configuration directory, add
   `--neo4j-conf CONFIG_DIRECTORY` to preflight, restore, and rollback. This is
   required for a `wary database`-managed Neo4j instance, whose configuration lives
   under its private `database/conf` directory. The selected home supplies the
   administration binaries; the selected configuration identifies the actual
   database storage. Use compatible Neo4j native dump/load versions on both machines.
4. Preview the restore, then apply it with a new private rollback directory:

   ```text
   wary exchange snapshot-restore EXCHANGE/SNAPSHOT --neo4j-home NEO4J_HOME --projection PROJECTION_GROUP_DIRECTORY --registry IDENTITY_DIRECTORY --ingestion INGESTION_DIRECTORY --bolt-port PORT --rollback ROLLBACK_DIRECTORY --consumer-receipt PREFLIGHT_FILE
   ```

   Add `--apply` only for
   the actual offline load. The operation refuses unfinished local projections
   and any committed local revision missing from the snapshot. It first saves
   the consumer's native database and matching state for rollback, then loads the
   canonical dump and companion state. Embedding and projection target bindings
   are rebound to the consumer's local database.
5. Start Neo4j through the installation's normal launcher, keeping writers paused,
   and run:

   ```text
   wary exchange snapshot-readback EXCHANGE/SNAPSHOT --ingestion INGESTION_DIRECTORY
   ```

   Readback compares the restored graph with the canonical witness, including
   identifiers and source evidence. Restart the normal reader and verify a known
   source through the memory surface before resuming writers. A successful
   offline load alone is not evidence that memory is live.

If restoration or readback fails, leave writers paused and use
`wary exchange snapshot-rollback --help` with the saved rollback directory and
the same stopped consumer target. Keep the rollback material until the refreshed
memory has passed readback and normal use.

Native snapshots carry the entire canonical database, including its other graph
groups. An existing consumer group outside the selected memory group may be
replaced only when it still matches the incoming canonical copy or the last
verified snapshot baseline. Changed or extra local groups stop the refresh.
Readback checks every transferred group. An initialized consumer graph and its
matching state are required; first-time empty-database seeding is a separate setup
operation. Peer curation decisions and automatic transfer scheduling are outside
this initial workflow.
