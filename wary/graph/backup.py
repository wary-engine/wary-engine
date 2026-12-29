"""Back up and restore one memory group with everything that has to travel with it (full-ingestion plan, step 4:
"Back up and restore graph, identity registry, checkpoints, accepted artifacts, relation decisions and feedback
references together. Isolation must cover the group-independent registry as well as graph labels.").

    python -m wary.graph.backup backup GROUP OUT_DIR [--registry DIR] [--reuse-if-current]
    python -m wary.graph.backup restore OUT_DIR NEW_GROUP --registry DIR
    python -m wary.graph.backup verify OUT_DIR NEW_GROUP --registry DIR      # parity of a restore against its backup
    python -m wary.graph.backup drop NEW_GROUP                               # remove a restored wary-dev-* group
    python -m wary.graph.backup inventory [--report-dir DIR]
    python -m wary.graph.backup reuse-check GROUP [--boundary-json FILE]
    python -m wary.graph.backup milestone {list,add,remove} ...
    python -m wary.graph.backup expire [--dry-run | --apply] [--confirm-name NAME]

Run with the Wary Python environment (python -m wary.graph.backup ...). Read-only on GROUP; restore writes only NEW_GROUP
(a wary-dev-* group), its projection log and the registry directory given, which may not be a protected registry (PROTECTED_REGISTRIES).

What one backup directory holds:
- graph.json: every node with group_id GROUP and every relationship touching one, all properties with their Neo4j
  value types (datetimes as ISO text, embeddings as stored);
- projection/projected.jsonl: the group's records-mode checkpoint (data/state/record-projection/GROUP);
- registry/<digest>.jsonl: the identity registry of every source in the group (group-independent; copied whole);
- artifacts/<revision>.json: the accepted artifact behind each projected revision, found by sha256 (a revision is the
  digest of its artifact), with the path it was found at;
- relations/: the group's rows of the relation log and the reviewed relation files they name;
- feedback/: band feedback files whose record resolves to a claim of the group;
- manifest.json: counts by label and type, sha256 and size of every file.

Uuids on restore: an object projected by records mode is keyed by records.ident(group, ...), so in NEW_GROUP it gets
ident(NEW_GROUP, same parts). That is what lets the loader recognize restored state instead of writing it again. An
object whose uuid does not derive that way (native extraction, communities) gets uuid5(BACKUP_NS, NEW_GROUP + old
uuid). Only schema-defined graph references travel to the new identifiers. Dialogue, quotes, external IDs, and
source-group review history keep their original values.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import uuid as uuidlib

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner
from wary.graph import projection_target
from wary.intake.process_lock import atomic_write_bytes, atomic_write_text, locked, relation_log_lock
ROOT = owner.ROOT
BACKUPS_ROOT = ROOT / 'data/backups'
RETENTION_LOCK_NAME = '.retention.lock'
PRODUCTION_REGISTRY = ROOT / 'data/state/record-identity-production'  # what production runs write (full-processing launcher)


def __getattr__(name: str):
    if name == 'URI':
        return owner.neo4j_settings()['uri']
    if name == 'DATABASE':
        return owner.neo4j_settings()['database']
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
DEV_REGISTRY = ROOT / 'data/state/record-identity'  # local development registry
DURABLE_REGISTRY = ROOT / 'data/state/record-identity-durable'  # durable batch registry
PROTECTED_REGISTRIES = (PRODUCTION_REGISTRY, DEV_REGISTRY, DURABLE_REGISTRY)  # a restore never writes into these
PROJECTION = ROOT / 'data/state/record-projection'
from wary.hooks.wary_prompt import MEMORY
FEEDBACK = MEMORY / 'feedback'
BACKUP_NS = uuidlib.UUID('0b7d4c1e-5a2f-4e61-9d3c-8a1f6e2b9c47')
FORMAT = owner.contract('backup')
LEGACY_FORMATS = (owner.contract('backup-1'),)  # manifests written before 2026-11-07 keep it; read as current
ARTIFACT_BOUNDARY_FILE = 'artifact-archive-boundary.json'
ARTIFACT_BOUNDARY_CONTRACT = owner.contract('artifact-archive-boundary-v1')
_HEX64 = re.compile(r'[0-9a-f]{64}')


def extended(path: Path) -> Path:
    """Filesystem-only Windows long-path spelling; manifests keep ordinary paths."""
    text = str(Path(path).resolve())
    if os.name == 'nt' and not text.startswith('\\\\?\\'):
        text = ('\\\\?\\UNC\\' + text[2:]) if text.startswith('\\\\') else '\\\\?\\' + text
    return Path(text)


def ordinary(path: Path) -> Path:
    text = str(path)
    if text.startswith('\\\\?\\UNC\\'):
        return Path('\\\\' + text[8:])
    return Path(text[4:] if text.startswith('\\\\?\\') else text)


def paths(directory: Path, pattern: str, *, recursive=False):
    """Iterate with long-path IO, returning original public path spelling."""
    directory = Path(directory)
    io_directory = extended(directory)
    iterator = io_directory.rglob(pattern) if recursive else io_directory.glob(pattern)
    for path in iterator:
        yield directory / path.relative_to(io_directory)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def digest(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def driver():
    from neo4j import GraphDatabase
    cfg = owner.neo4j_settings()
    return GraphDatabase.driver(cfg['uri'], auth=(cfg['user'], cfg['password']))


def effective_registry(explicit=None):
    from wary.graph import identity
    configured = owner.env('IDENTITY_REGISTRY')
    if explicit and configured and extended(explicit) != extended(configured):
        raise SystemExit('--registry differs from the configured writer identity registry')
    return ordinary(Path(explicit or configured or identity.REGISTRY).resolve())


def registry_logical(record, registry):
    from wary.graph import identity
    head, revision, key = record.split(':')
    if not re.fullmatch('[a-f0-9]{16}', head):
        return None
    ledger = extended(registry / (head + '.jsonl'))
    if not ledger.is_file():
        return None
    rows = [json.loads(line) for line in ledger.read_bytes().splitlines() if line.strip()]
    match = next((r['logical'] for a in identity.assignments(rows) if a['revision'].startswith(revision)
                  for r in a['records'] if r['key'] == key), None)
    return identity.current(match, rows) if match else None


def relation_log() -> Path:
    from wary.extract import runtime_profile
    cfg = owner.neo4j_settings()
    return runtime_profile.record_directory(cfg['uri'], cfg['database']) / 'relations.jsonl'


def projection_path(group: str, root: Path | None = None) -> Path:
    """One named, direct child; refuse separators, Windows path aliases and redirected folders."""
    from wary.graph import records
    try:
        return records.group_directory(PROJECTION if root is None else root, group)
    except records.ProjectionRefused as exc:
        raise SystemExit(str(exc)) from exc


# --- graph export -------------------------------------------------------------------------------------------

# Temporal values travel as Neo4j's own text and are rebuilt by Neo4j's own constructor, so an offset ('Z') stays an
# offset and a named zone stays named: a driver round trip turned '...Z' into '...Z[UTC]' (first restore, 2026-10-23).
TEMPORAL = {'ZONED DATETIME NOT NULL': 'datetime', 'LOCAL DATETIME NOT NULL': 'localdatetime',
            'DATE NOT NULL': 'date', 'ZONED TIME NOT NULL': 'time', 'LOCAL TIME NOT NULL': 'localtime',
            'DURATION NOT NULL': 'duration'}


def encode(props: dict, types: dict, text: dict) -> dict:
    out = {}
    for k, v in sorted(props.items()):
        kind = types[k]
        if kind in TEMPORAL:
            out[k] = {'$t': TEMPORAL[kind], 'v': text[k]}
        elif kind.startswith('LIST') and any(t.split()[0] in kind for t in ('DATE', 'TIME', 'DURATION', 'DATETIME')):
            raise SystemExit(f'unsupported temporal list property {k}')
        else:
            out[k] = v
    return out


def split(props: dict) -> dict:
    """Plain properties, temporal ones (rebuilt in Cypher) and embeddings (written as vectors, as Graphiti does)."""
    return dict(props={k: v for k, v in props.items() if not isinstance(v, dict) and not k.endswith('_embedding')},
                temporal=[[k, v['$t'], v['v']] for k, v in props.items() if isinstance(v, dict)],
                vectors=[[k, v] for k, v in props.items() if k.endswith('_embedding') and not isinstance(v, dict)])


TEMPORAL_SET = ('FOREACH (kv IN [x IN row.temporal WHERE x[1] = "datetime"] | SET {v}[kv[0]] = datetime(kv[2])) '
                'FOREACH (kv IN [x IN row.temporal WHERE x[1] = "localdatetime"] | SET {v}[kv[0]] = localdatetime(kv[2])) '
                'FOREACH (kv IN [x IN row.temporal WHERE x[1] = "date"] | SET {v}[kv[0]] = date(kv[2])) '
                'FOREACH (kv IN [x IN row.temporal WHERE x[1] = "time"] | SET {v}[kv[0]] = time(kv[2])) '
                'FOREACH (kv IN [x IN row.temporal WHERE x[1] = "localtime"] | SET {v}[kv[0]] = localtime(kv[2])) '
                'FOREACH (kv IN [x IN row.temporal WHERE x[1] = "duration"] | SET {v}[kv[0]] = duration(kv[2])) ')
TEXT = ("[k IN keys({v}) WHERE valueType({v}[k]) IN $temporal | [k, toString({v}[k])]] AS text")


def _progress(phase, state, **details):
    """Keep long captures observable without mixing progress into CLI receipts."""
    print(json.dumps(dict(status='backup_progress', phase=phase, state=state, **details)),
          file=sys.stderr, flush=True)


def _export_rows(session, query, group, phase):
    started = time.monotonic()
    _progress(phase, 'started', rows=0)
    rows = []
    for record in session.run(query, g=group, temporal=list(TEMPORAL)):
        rows.append(record.data())
        if len(rows) == 1 or len(rows) % 1000 == 0:
            _progress(phase, 'reading', rows=len(rows), elapsed_seconds=round(time.monotonic() - started, 3))
    _progress(phase, 'complete', rows=len(rows), elapsed_seconds=round(time.monotonic() - started, 3))
    return rows


def export(session, group: str) -> dict:
    # Stream in native store order and sort in Python: sorting in Cypher before
    # reading properties(n)/properties(r) turns a sequential scan into tens of
    # thousands of random property-store seeks once a group grows past ~10k nodes.
    nodes = _export_rows(session,
        'MATCH (n {group_id: $g}) RETURN n.uuid AS uuid, labels(n) AS labels, properties(n) AS props, '
        '[k IN keys(n) | [k, valueType(n[k])]] AS types, ' + TEXT.format(v='n'),
        group, 'export_nodes')
    rels = _export_rows(session,
        'MATCH (a)-[r]->(b) WHERE r.group_id = $g OR a.group_id = $g OR b.group_id = $g '
        'RETURN type(r) AS type, a.uuid AS start, b.uuid AS end, a.group_id AS start_group, b.group_id AS end_group, '
        'properties(r) AS props, [k IN keys(r) | [k, valueType(r[k])]] AS types, ' + TEXT.format(v='r'),
        group, 'export_relationships')
    _progress('validate_and_sort', 'started', nodes=len(nodes), relationships=len(rels))
    outside = [r for r in rels if r['start_group'] != group or r['end_group'] != group]
    if outside:
        raise SystemExit(f'{len(outside)} relationships cross out of {group}; a group backup cannot carry them')
    uuids = [n['uuid'] for n in nodes]
    if None in uuids or len(set(uuids)) != len(uuids):
        raise SystemExit('nodes without a unique uuid; endpoints could not be restored')
    nodes.sort(key=lambda n: n['uuid'])
    rels.sort(key=lambda r: (
        r['type'],
        r['props'].get('uuid') is None,
        '' if r['props'].get('uuid') is None else str(r['props'].get('uuid')),
        r['start'] or '',
        r['end'] or '',
    ))
    _progress('validate_and_sort', 'complete', nodes=len(nodes), relationships=len(rels))
    _progress('encode_nodes', 'started', rows=0)
    for i, n in enumerate(nodes, 1):
        n['types'] = dict(n['types'])
        n['props'] = encode(n['props'], n['types'], dict(n.pop('text')))
        if i % 1000 == 0:
            _progress('encode_nodes', 'encoding', rows=i)
    _progress('encode_nodes', 'complete', rows=len(nodes))
    _progress('encode_relationships', 'started', rows=0)
    for i, r in enumerate(rels, 1):
        del r['start_group'], r['end_group']
        r['types'] = dict(r['types'])
        r['props'] = encode(r['props'], r['types'], dict(r.pop('text')))
        if i % 1000 == 0:
            _progress('encode_relationships', 'encoding', rows=i)
    _progress('encode_relationships', 'complete', rows=len(rels))
    return dict(group=group, nodes=nodes, relationships=rels)


def counts(graph: dict) -> dict:
    return dict(nodes=dict(sorted(Counter(':'.join(sorted(n['labels'])) for n in graph['nodes']).items())),
                relationships=dict(sorted(Counter(r['type'] for r in graph['relationships']).items())))


def record_state(graph: dict) -> list:
    """(logical id, revision, current, invalid_at, relations) of every record edge."""
    out = []
    for r in graph['relationships']:
        p = r['props']
        if r['type'] == 'RELATES_TO' and p.get(owner.prop('logical_id')):
            invalid = p.get('invalid_at')
            out.append((p[owner.prop('logical_id')], p.get(owner.prop('revision')), p.get(owner.prop('current')),
                        invalid['v'] if isinstance(invalid, dict) else invalid, p.get(owner.prop('relations'))))
    return sorted(out, key=lambda x: tuple('' if v is None else str(v) for v in x))


# --- uuid remapping -----------------------------------------------------------------------------------------

def remap_table(graph: dict, new: str) -> tuple[dict, Counter]:
    """old uuid -> new uuid. records.ident parts are re-derived from what each object stores, and used only when
    they reproduce the old uuid under the old group."""
    from wary.intake import owner
    from wary.graph import records
    from wary.graph.records import ident
    old = graph['group']
    table, how = {}, Counter()

    def put(u, parts, kind):
        if parts and ident(old, *parts[0]) == u:
            table[u] = ident(new, *parts[1])
            how[kind + ':ident'] += 1
        else:
            table[u] = str(uuidlib.uuid5(BACKUP_NS, new + '\x1f' + u))
            how[kind + ':uuid5'] += 1

    for n in graph['nodes']:
        p, u = n['props'], n['uuid']
        if 'Episodic' in n['labels'] and p.get('name'):
            put(u, (('episode', p['name']), ('episode', p['name'])), 'episode')
        elif 'Entity' in n['labels'] and p.get(owner.prop('scope')):
            labels = [x for x in n['labels'] if x != 'Entity']
            raw_slug = str(p.get('name') or '').strip().lower()
            is_owner_entity = owner.is_owner_name(p.get('name')) or owner.is_owner_role(raw_slug)
            if p[owner.prop('scope')] == 'shared' and is_owner_entity:
                slug = owner.owner_slug()
                if raw_slug and ident(old, 'entity', slug) != u and ident(old, 'entity', raw_slug) == u:
                    slug = raw_slug
                key = ('entity', slug)
            elif p[owner.prop('scope')] == 'shared' and len(labels) == 1 and labels[0] in records.SHARED_LABELS:
                key = ('entity', *records.entity_key('', labels[0], p['name']))
            elif p[owner.prop('scope')] == 'shared' and len(labels) == 1 and labels[0] in records.person_names.THING_LABELS:
                key = ('entity', 'shared', labels[0], records.name_key(labels[0], p['name']))  # as entity_key shares it
            elif len(labels) == 1:
                key = ('entity', p[owner.prop('scope')], labels[0], p['name'].lower())
            else:
                key = None
            put(u, (key, key) if key else None, 'entity')
        else:
            put(u, None, ':'.join(sorted(n['labels'])))
    for r in graph['relationships']:
        p, u = r['props'], r['props'].get('uuid')
        if u is None:
            continue
        if r['type'] == 'RELATES_TO' and p.get(owner.prop('record_id')):
            put(u, (('record', p[owner.prop('record_id')]), ('record', p[owner.prop('record_id')])), 'record')
        elif r['type'] == 'MENTIONS' and r['start'] in table and r['end'] in table:
            put(u, (('mentions', r['start'], r['end']), ('mentions', table[r['start']], table[r['end']])), 'mention')
        else:
            put(u, None, r['type'])
    if len(set(table.values())) != len(table):
        raise SystemExit('uuid remap is not one-to-one')
    return table, how


def map_ids(row, fields, translate):
    for key in fields:
        if isinstance(row.get(key), str):
            row[key] = translate(row[key])


def object_rows(value):
    return (row for row in value if isinstance(row, dict)) if isinstance(value, list) else ()


EVIDENCE_FIELDS = ('evidence', 'ended_evidence', 'adoption')


def map_evidence(payload, kind, translate):
    if kind == 'adoption':
        spans = (span for act in object_rows(payload) for span in object_rows(act.get('evidence')))
    else:
        spans = object_rows(payload)
    for span in spans:
        if 'external' in span:
            continue
        map_ids(span, ('episode',), translate)
        for segment in object_rows(span.get('episode_ranges')):
            map_ids(segment, ('episode',), translate)


def map_correspondence(payload, translate):
    # Active read metadata is sealed for consistency. Preserve the original review and native pins,
    # then rederive that seal for the translated witness references.
    from wary.graph import assertion_correspondence as ac, claim_consolidation as claims
    try:
        entry = ac.validate_entry(payload)
    except ValueError:
        return payload
    for witness in entry['witnesses']:
        map_ids(witness, ('edge_uuid',), translate)
    for ruling in entry['review']['rulings']:
        ruling['members'] = sorted(translate(uid) for uid in ruling['members'])
    entry['witnesses'].sort(key=lambda row: row['edge_uuid'])
    entry['review']['rulings'].sort(key=ac.dumps)
    entry['entry_digest'] = claims.digest({k: v for k, v in entry.items() if k != 'entry_digest'})
    return entry


def map_json_property(text, kind, translate):
    if not isinstance(text, str):
        return text
    try:
        payload = json.loads(text)
    except ValueError:
        return text
    before = json.dumps(payload, ensure_ascii=False)
    if kind in EVIDENCE_FIELDS:
        map_evidence(payload, kind, translate)
    elif kind == 'attribute_evidence' and isinstance(payload, dict):
        for spans in payload.values():
            for span in object_rows(spans):
                if span.get('origin_kind') == 'edge_extraction':
                    map_ids(span, ('edge_uuid',), translate)
    elif kind in ('entity_binding', 'entity_bindings'):
        for decision in (payload,) if isinstance(payload, dict) else object_rows(payload):
            map_ids(decision, ('candidate_uuid', 'resolved_uuid'), translate)
    elif kind == 'assertion_correspondence':
        payload = map_correspondence(payload, translate)
    after = json.dumps(payload, ensure_ascii=False)
    return text if before == after else after


def map_graph_properties(props, labels, rel_type, translate):
    out = dict(props)
    scalar = ['uuid']
    lists = []
    json_fields = ('attribute_evidence',)
    if 'Episodic' in labels:
        lists.append('entity_edges')  # records.commit and Graphiti's reverse citation list
    if 'Saga' in labels:
        scalar.extend(('first_episode_uuid', 'last_episode_uuid'))
    if 'ArtifactPassage' in labels:
        scalar.extend(('episode', 'work'))  # imported artifacts, consumed by recall.node_reads
    if 'Entity' in labels:
        json_fields += ('entity_bindings',)
    if rel_type == 'RELATES_TO':
        scalar.extend(('source_uuid', 'target_uuid'))
        lists.append('episodes')
        json_fields += (*EVIDENCE_FIELDS, 'entity_binding', 'entity_bindings', 'assertion_correspondence')
    map_ids(out, scalar, translate)
    for key in lists:
        if isinstance(out.get(key), list):
            out[key] = [translate(uid) if isinstance(uid, str) else uid for uid in out[key]]
    for kind in json_fields:
        key = owner.prop(kind)
        if key in out:
            out[key] = map_json_property(out[key], kind, translate)
    return out


def remapped(graph: dict, new: str, table: dict) -> dict:
    def props(row, *, node):
        out = map_graph_properties(row['props'], row.get('labels', ()), row.get('type'),
                                   lambda uid: table.get(uid, uid))
        if node or 'group_id' in out:
            out['group_id'] = new
        return out
    return dict(group=new,
                nodes=[dict(n, uuid=table[n['uuid']], props=props(n, node=True)) for n in graph['nodes']],
                relationships=[dict(r, start=table[r['start']], end=table[r['end']],
                                    props=props(r, node=False))
                               for r in graph['relationships']])


def old_graph_references(graph, table):
    changed = {old for old, new in table.items() if old != new}
    if not changed:
        return set()
    found = set()

    def observe(uid):
        if uid in changed:
            found.add(uid)
        return uid

    for node in graph['nodes']:
        observe(node['uuid'])
        map_graph_properties(node['props'], node['labels'], None, observe)
    for edge in graph['relationships']:
        observe(edge['start'])
        observe(edge['end'])
        map_graph_properties(edge['props'], (), edge['type'], observe)
    return found


# --- backup -------------------------------------------------------------------------------------------------

def load_artifact_boundary(raw: bytes | str, *, schema_prefix: str | None = None) -> dict:
    """Validate an owner-sealed historical accepted-artifact archive boundary."""
    try:
        text = raw.decode('utf-8') if isinstance(raw, (bytes, bytearray)) else raw
        data = json.loads(text)
    except (ValueError, UnicodeError) as exc:
        raise SystemExit('invalid artifact archive boundary: malformed JSON') from exc
    expected_contract = f'{schema_prefix}-artifact-archive-boundary-v1' if schema_prefix else ARTIFACT_BOUNDARY_CONTRACT
    if not isinstance(data, dict) or data.get('contract') != expected_contract:
        raise SystemExit('invalid artifact archive boundary: unrecognized contract')
    for field in ('origin_group', 'approved_by', 'approved_at', 'reason'):
        value = data.get(field)
        if not isinstance(value, str) or not value.strip():
            raise SystemExit(f'invalid artifact archive boundary: missing {field}')
    try:
        approved = datetime.fromisoformat(data['approved_at'])
    except ValueError as exc:
        raise SystemExit('invalid artifact archive boundary: invalid approved_at timestamp') from exc
    if approved.utcoffset() is None:
        raise SystemExit('invalid artifact archive boundary: approved_at must include a timezone offset')
    revisions = data.get('revisions')
    if (not isinstance(revisions, list) or not revisions
            or any(not isinstance(r, str) or not _HEX64.fullmatch(r) for r in revisions)):
        raise SystemExit('invalid artifact archive boundary: revisions must be a non-empty list of 64-hex digests')
    if revisions != sorted(set(revisions)):
        raise SystemExit('invalid artifact archive boundary: revisions must be sorted and unique')
    expected_sha = digest(json.dumps(revisions, separators=(',', ':')))
    if data.get('revisions_sha256') != expected_sha:
        raise SystemExit('invalid artifact archive boundary: revisions_sha256 mismatch')
    return dict(
        contract=data['contract'],
        origin_group=data['origin_group'],
        approved_by=data['approved_by'],
        approved_at=data['approved_at'],
        reason=data['reason'],
        revisions=frozenset(revisions),
        revisions_sha256=expected_sha,
    )


def make_artifact_boundary(*, origin_group: str, approved_by: str, approved_at: str,
                           reason: str, revisions) -> dict:
    """Build and validate a canonical owner-sealed historical artifact archive boundary."""
    ordered = sorted(set(revisions))
    payload = dict(
        contract=ARTIFACT_BOUNDARY_CONTRACT,
        origin_group=origin_group,
        approved_by=approved_by,
        approved_at=approved_at,
        reason=reason,
        revisions=ordered,
        revisions_sha256=digest(json.dumps(ordered, separators=(',', ':'))),
    )
    load_artifact_boundary(json.dumps(payload))
    return payload


def _projection_artifact_boundary(group: str) -> dict | None:
    path = extended(projection_path(group) / ARTIFACT_BOUNDARY_FILE)
    if not path.exists() and not path.is_symlink():
        return None
    if not path.is_file() or path.is_symlink():
        raise SystemExit(f'invalid artifact archive boundary: {path}')
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise SystemExit('invalid artifact archive boundary: unreadable file') from exc
    return load_artifact_boundary(raw)


def find_artifacts(revisions: set, *, prior_manifests=None, runs=(), optional_revisions=()) -> dict:
    """revision -> path of the accepted artifact whose sha256 (json.dumps sort_keys) is that revision."""
    # The SHA256 algorithm below can only produce 64 lowercase hex digits.
    # Side writers deliberately use CONTRACT as wary_revision (links.base,
    # philosophy.project, project_context.project); callers still report these
    # unresolved markers in missing_artifacts rather than dropping any records.
    revisions = {r for r in revisions if isinstance(r, str) and _HEX64.fullmatch(r)}
    optional = {r for r in optional_revisions if isinstance(r, str) and _HEX64.fullmatch(r)} - revisions
    wanted = revisions | optional
    if not wanted:
        return {}
    found = {}
    # Existing backup metadata locates exact immutable copies without parsing
    # graph.json or unrelated JSON. Never trust a locator without both checks.
    manifests = (sorted(paths(ROOT / 'data/backups', '*/manifest.json'))
                 if prior_manifests is None else prior_manifests)
    for manifest_path in manifests:
        try:
            manifest_path = Path(manifest_path)
            manifest = json.loads(extended(manifest_path).read_text(encoding='utf-8'))
            if manifest.get('format') not in (FORMAT, *LEGACY_FORMATS):
                continue
            for revision in sorted(wanted - set(found)):
                if revision not in manifest.get('artifacts', {}):
                    continue
                rel = f'artifacts/{revision}.json'
                meta = manifest.get('files', {}).get(rel)
                if not meta:
                    continue
                candidate = manifest_path.parent / rel
                try:
                    raw = extended(candidate).read_bytes()
                    if sha(raw) != meta['sha256']:
                        continue
                    artifact = json.loads(raw)
                except (OSError, ValueError, UnicodeDecodeError, KeyError, TypeError):
                    continue
                if (isinstance(artifact, dict) and all(k in artifact for k in ('records', 'ref', 'contract'))
                        and digest(json.dumps(artifact, sort_keys=True)) == revision):
                    found[revision] = candidate
        except (OSError, ValueError, UnicodeDecodeError, KeyError, TypeError):
            continue
        if set(found) == wanted:
            return found
    def _inspect_candidate(path: Path) -> None:
        try:
            raw = extended(path).read_bytes()
        except OSError:
            return
        if b'"records"' not in raw or b'"ref"' not in raw or b'"contract"' not in raw:
            return
        try:
            artifact = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            return
        if isinstance(artifact, dict) and 'records' in artifact and 'ref' in artifact and 'contract' in artifact:
            revision = digest(json.dumps(artifact, sort_keys=True))
            if revision in wanted and revision not in found:
                found[revision] = path

    # Explicit --run directories are checked for both required and optional (waived) revisions,
    # allowing historical artifacts to be absorbed if recovered later.
    for run in runs:
        for path in sorted(paths(run, '*.json', recursive=True)):
            if len(found) == len(wanted):
                return found
            if path.name == 'graph.json':
                continue
            _inspect_candidate(path)
    # Once every required (unwaived) revision is located, avoid walking ROOT/data
    # repeatedly searching for permanently archived historical revisions.
    if revisions <= set(found):
        return found
    # Check canonical live/run accepted.json files first before walking unrelated trees
    # (such as chat-export caches or MLflow traces) under ROOT/data.
    seen_fast: set[Path] = set()
    for base in (ROOT / 'data/runs/live', ROOT / 'data/runs'):
        if not extended(base).is_dir():
            continue
        for path in sorted(paths(base, 'accepted.json', recursive=True)):
            if revisions <= set(found):
                return found
            if path in seen_fast:
                continue
            seen_fast.add(path)
            _inspect_candidate(path)
    if revisions <= set(found):
        return found
    # Preserve complete legacy discovery for missing, stale or corrupt locators.
    for path in sorted(paths(ROOT / 'data', '*.json', recursive=True)):
        if revisions <= set(found):
            break
        if path in seen_fast:
            continue
        # These are the graph exports produced by this module (including nested
        # nightly follow-on backups under data/runs/), not accepted record
        # artifacts. They can be gigabytes each, including this backup's
        # just-written graph.json, so do not load them during artifact lookup.
        if path.name == 'graph.json':
            continue
        _inspect_candidate(path)
    return found


def write(path: Path, data: bytes, files: dict, base: Path):
    extended(path.parent).mkdir(parents=True, exist_ok=True)
    extended(path).write_bytes(data)
    files[path.relative_to(base).as_posix()] = dict(sha256=sha(data), bytes=len(data))


def _write_graph(path: Path, graph: dict, files: dict, base: Path):
    """Preserve json.dumps bytes without allocating its graph-sized str/bytes pair.

    Writes to a unique sibling temp file, fsyncs, and atomically replaces `path` so
    an interrupted backup never leaves a torn `graph.json`.
    """
    ext_path = extended(path)
    ext_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = ext_path.with_name(f'.{path.name}.{os.getpid()}.{uuidlib.uuid4().hex[:8]}.tmp')
    digest = hashlib.sha256()
    size = 0
    pending, pending_size = [], 0
    reported = 0
    started = time.monotonic()
    _progress('write_graph', 'started', bytes=0)
    try:
        with tmp_path.open('wb') as stream:
            for text in json.JSONEncoder(ensure_ascii=False).iterencode(graph):
                data = text.encode('utf-8')
                pending.append(data)
                pending_size += len(data)
                if pending_size >= 256 * 1024:
                    block = b''.join(pending)
                    stream.write(block)
                    digest.update(block)
                    size += len(block)
                    pending, pending_size = [], 0
                    if size - reported >= 8 * 1024 * 1024:
                        _progress('write_graph', 'writing', bytes=size,
                                  elapsed_seconds=round(time.monotonic() - started, 3))
                        reported = size
            if pending:
                block = b''.join(pending)
                stream.write(block)
                digest.update(block)
                size += len(block)
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(6):
            try:
                os.replace(tmp_path, ext_path)
                break
            except PermissionError:
                if os.name != 'nt' or attempt == 5:
                    raise
                time.sleep(0.05 * (attempt + 1))
    finally:
        tmp_path.unlink(missing_ok=True)
    files[path.relative_to(base).as_posix()] = dict(sha256=digest.hexdigest(), bytes=size)
    _progress('write_graph', 'complete', bytes=size, elapsed_seconds=round(time.monotonic() - started, 3))


def group_relation_rows(log: Path, group: str) -> list[dict]:
    source = extended(log)
    if not source.exists():
        return []
    rows = (json.loads(line) for line in source.read_text(encoding='utf-8').split('\n') if line.strip())
    return [row for row in rows if row.get('group') == group]


def relation_log_bytes(rows: list[dict]) -> bytes:
    return ''.join(json.dumps(row) + '\n' for row in rows).encode('utf-8')


def _relation_file_name(row: dict) -> str:
    raw = str(row['source']).replace('\\', '/')
    base = raw.rsplit('/', 1)[-1]
    return f"{row['digest'][:16]}-{base}"


def reviewed_relation(row: dict) -> tuple[str, bytes | None]:
    src = Path(row['source'])
    name = _relation_file_name(row)
    path = extended(src)
    if path.exists():
        raw = path.read_bytes()
        decoded = raw.decode('utf-8').replace('\r\n', '\n').replace('\r', '\n')
        if digest(decoded) == row['digest']:
            return name, raw
    return name, None


def group_feedback(refs, record_ids, logicals, registry):
    heads = {digest(ref)[:16] for ref in refs}
    for path in sorted(paths(FEEDBACK, '*.json', recursive=True)) if extended(FEEDBACK).exists() else []:
        try:
            row = json.loads(extended(path).read_text(encoding='utf-8'))
        except ValueError:
            continue
        record = row.get('record') or ''
        logical = row.get('logical')
        if (record in record_ids or logical in logicals or
                (record.split(':')[0] in heads and record.count(':') == 2 and registry_logical(record, registry) in logicals)):
            yield path, record, logical or (registry_logical(record, registry) if record.count(':') == 2 else None)


def _live_boundary(group, registry):
    from wary.graph.backup_retention import compute_state_boundary

    config = owner.neo4j_settings()
    with driver() as d, d.session(database=config['database'], default_access_mode='READ') as session:
        graph = session.execute_read(export, group)
    boundary = compute_state_boundary(group, registry=registry, graph_counts_and_fingerprint=dict(
        graph=graph, database=config['database'], uri=config['uri'], purpose='group_restore'))
    return boundary, graph


def retention_root_lock(backups_root):
    root = BACKUPS_ROOT.resolve()
    candidate = Path(backups_root).resolve()
    return (root if candidate.is_relative_to(root) else candidate) / RETENTION_LOCK_NAME


def retention_lock_path(out):
    """Use the repository backup root for its descendants, or the external backup's parent."""
    return retention_root_lock(Path(out).resolve().parent)


def _preflight_checkpoint_artifacts(group, *, runs=()):
    """Reject known missing recovery artifacts before exporting the live graph.

    This checks only required revisions already known from the checkpoint. The
    full graph union and require_complete still govern the finished backup.
    """
    boundary = _projection_artifact_boundary(group)
    waived = boundary['revisions'] if boundary is not None else frozenset()
    checkpoint = extended(projection_path(group) / 'projected.jsonl')
    if not checkpoint.exists():
        return {}
    try:
        rows = [json.loads(line) for line in checkpoint.read_bytes().splitlines() if line.strip()]
        if any(not isinstance(row, dict) or not isinstance(row.get('ref'), str)
               or not isinstance(row.get('revision'), str) for row in rows):
            raise ValueError('checkpoint row lacks ref or revision')
    except (OSError, ValueError, UnicodeError) as exc:
        raise SystemExit('backup preflight: malformed or unreadable projection checkpoint') from exc
    required = {row['revision'] for row in rows if row.get('status') == 'committed'
                and _HEX64.fullmatch(row['revision'])}
    unwaived = required - waived
    optional = required & waived
    found = find_artifacts(unwaived, runs=runs, optional_revisions=optional)
    missing = unwaived - set(found)
    if missing:
        raise SystemExit('backup preflight: missing accepted artifacts for committed checkpoint revisions: '
                         + ', '.join(sorted(missing)))
    return found


def backup(group: str, out: Path, registry: Path | None = None, *, reuse_if_current=False,
           max_age_hours=None, runs=()) -> dict:
    runs = tuple(Path(path).resolve() for path in runs)
    for run in runs:
        if not extended(run).is_dir():
            raise SystemExit(f'Ingest run directory does not exist: {run}')
    registry = effective_registry(registry)
    directory = projection_path(group)
    out = ordinary(Path(out).resolve())
    # Graph snapshots contain the entire plaintext corpus. Refuse a Git-visible destination.
    checkout = next((p for p in (out, *out.parents) if (p / '.git').exists()), None)
    if checkout:
        for name in ('graph.json', 'manifest.json'):
            rel = str((out / name).relative_to(checkout))
            if subprocess.run(['git', '-C', str(checkout), 'check-ignore', '-q', '--', rel]).returncode:
                raise SystemExit('backup destination is visible to Git; use an ignored data/backups directory or an external folder')
    exclusion = retention_lock_path(out)
    with locked(directory / 'ingest.lock', timeout=0), locked(exclusion), relation_log_lock(relation_log()):
        projection_target.check(directory, owner.neo4j_settings())
        if not reuse_if_current:
            return _backup_locked(group, out, registry, runs=runs)
        from wary.graph.backup_retention import find_reusable_backup

        preflight_artifacts = _preflight_checkpoint_artifacts(group, runs=runs)
        boundary, graph = _live_boundary(group, registry)
        decision = find_reusable_backup(exclusion.parent, group, live_boundary=boundary,
                                        max_age_hours=max_age_hours, require_sha_verify=True)
        if decision['reusable']:
            return dict(reused=True, backup=decision['candidate'], reuse_check=decision)
        return dict(_backup_locked(group, out, registry, graph=graph, runs=runs,
                                   preflight_artifacts=preflight_artifacts),
                    reused=False, reuse_check=decision)


def _backup_locked(group: str, out: Path, registry: Path, *, graph=None, runs=(),
                   preflight_artifacts: dict | None = None) -> dict:
    runs = tuple(runs)
    if preflight_artifacts is None:
        preflight_artifacts = _preflight_checkpoint_artifacts(group, runs=runs) if graph is None else {}
    _progress('backup', 'started')
    projection = projection_path(group) / 'projected.jsonl'
    out = ordinary(Path(out))
    if extended(out).exists() and any(extended(out).iterdir()):
        raise SystemExit(f'{out} is not empty')
    extended(out).mkdir(parents=True, exist_ok=True)
    files = {}
    d = driver()
    db = owner.neo4j_settings()['database']
    try:
        with d.session(database=db, default_access_mode='READ') as s:
            if graph is None:
                graph = s.execute_read(export, group)
            _progress('database_metadata', 'started')
            version = s.run('CALL dbms.components() YIELD versions RETURN versions[0] AS v').data()[0]['v']
            _progress('database_metadata', 'complete')
    finally:
        d.close()
    if not graph['nodes']:
        raise SystemExit(f'group {group} is empty')
    _write_graph(out / 'graph.json', graph, files, out)

    _progress('collect_companions', 'started')
    edges = [r['props'] for r in graph['relationships'] if r['type'] == 'RELATES_TO']
    refs = {p[owner.prop('source_ref')] for p in edges if p.get(owner.prop('source_ref'))}
    logicals = {p[owner.prop('logical_id')] for p in edges if p.get(owner.prop('logical_id'))}
    record_ids = {p[owner.prop('record_id')] for p in edges if p.get(owner.prop('record_id'))}

    # Checkpoint: the records-mode projection log.
    log_rows = []
    if extended(projection).exists():
        write(out / 'projection/projected.jsonl', extended(projection).read_bytes(), files, out)
        log_rows = [json.loads(x) for x in extended(out / 'projection/projected.jsonl').read_bytes().splitlines() if x.strip()]
    refs = sorted(refs | {row['ref'] for row in log_rows})
    for p in paths(projection.parent, '*'):
        if p.name not in ('projected.jsonl', 'ingest.lock'):
            ext = extended(p)
            if not ext.is_file() or ext.is_symlink():
                raise SystemExit(f'unrecognized projection state: {p}')
            write(out / 'projection' / p.name, ext.read_bytes(), files, out)
    # Identity registry, per source in the group.
    missing_registry = []
    required_ledgers = {r['ref'] for r in log_rows} | {p[owner.prop('source_ref')] for p in edges
                        if p.get(owner.prop('logical_id')) and str(p.get(owner.prop('contract'), '')).startswith(owner.contract('record'))}
    for ref in refs:
        p = registry / (digest(ref)[:16] + '.jsonl')
        if extended(p).exists():
            write(out / 'registry' / p.name, extended(p).read_bytes(), files, out)
        elif ref in required_ledgers:
            missing_registry.append(ref)
    # Accepted artifacts: one per projected revision, located by content digest.
    boundary_rel = 'projection/' + ARTIFACT_BOUNDARY_FILE
    boundary = (load_artifact_boundary(extended(out / boundary_rel).read_bytes())
                if boundary_rel in files else None)
    waived = boundary['revisions'] if boundary is not None else frozenset()
    revisions = {r['revision'] for r in log_rows} | {p[owner.prop('revision')] for p in edges if p.get(owner.prop('revision'))}
    committed_revisions = {r['revision'] for r in log_rows if r.get('status') == 'committed'} | {
        p[owner.prop('revision')] for p in edges
        if p.get(owner.prop('revision')) and p.get(owner.prop('committed'))
    }
    artifacts = {rev: path for rev, path in preflight_artifacts.items() if rev in revisions}
    remaining = revisions - set(artifacts)
    if remaining:
        # Only committed, unwaived revisions are required by require_complete();
        # waived and uncommitted (e.g. historical planned-only) revisions are
        # still collected opportunistically from prior backups and --run dirs
        # without forcing a full ROOT/data crawl when absent.
        unwaived_remaining = {r for r in remaining if r in committed_revisions and r not in waived}
        optional_remaining = remaining - unwaived_remaining
        artifacts.update(find_artifacts(unwaived_remaining, runs=runs, optional_revisions=optional_remaining))
    for revision, path in artifacts.items():
        write(out / 'artifacts' / f'{revision}.json', extended(path).read_bytes(), files, out)
    # Relation decisions: the log rows for this group and the reviewed files they applied.
    relation_rows = group_relation_rows(relation_log(), group)
    relation_files = {}
    for row in relation_rows:
        src = Path(row['source'])
        name, raw = reviewed_relation(row)
        if raw is not None:
            if name not in relation_files:
                write(out / 'relations' / name, raw, files, out)
            relation_files[name] = str(src)
        else:
            relation_files[name] = None  # the applied file changed or moved; the log row still travels
    if relation_rows:
        write(out / 'relations/log.jsonl', relation_log_bytes(relation_rows), files, out)
    # Feedback that names a claim of the group: its record id is the group's, or resolves to one of its claims.
    feedback = []
    for path, record, logical in group_feedback(refs, record_ids, logicals, registry):
        rel = path.relative_to(FEEDBACK).as_posix()
        write(out / 'feedback' / rel, extended(path).read_bytes(), files, out)
        feedback.append(dict(file=rel, record=record, logical=logical))
    _progress('collect_companions', 'complete')

    neo_cfg = owner.neo4j_settings()
    manifest = dict(
        format=FORMAT, group=group, created_at=datetime.now(timezone.utc).isoformat(timespec='seconds'),
        neo4j=dict(uri=neo_cfg['uri'], database=neo_cfg['database'], version=version), registry=str(registry), counts=counts(graph),
        records=len(record_ids), logical_ids=len(logicals), sources=refs, missing_registry=missing_registry,
        artifacts={r: str(p.relative_to(ROOT) if p.is_relative_to(ROOT) else p) for r, p in artifacts.items()},
        missing_artifacts=sorted(revisions - set(artifacts)),
        artifact_lookup=dict(non_digest_revisions=sorted(r for r in revisions
                            if not isinstance(r, str) or not _HEX64.fullmatch(r)),
                            digest_revisions_requested=sum(isinstance(r, str) and bool(_HEX64.fullmatch(r))
                                                           for r in revisions)), relation_rows=len(relation_rows),
        relation_files=relation_files, feedback=feedback, files=files)
    if boundary is not None:
        waived_missing = [r for r in committed_revisions if _HEX64.fullmatch(r) and r not in artifacts and r in waived]
        manifest['artifact_archive_boundary'] = dict(
            file=boundary_rel,
            sha256=files[boundary_rel]['sha256'],
            contract=boundary['contract'],
            origin_group=boundary['origin_group'],
            approved_by=boundary['approved_by'],
            approved_at=boundary['approved_at'],
            revisions_sha256=boundary['revisions_sha256'],
            waived_count=len(waived_missing),
        )
    _progress('validate_complete', 'started')
    require_complete(out, manifest, graph)
    _progress('validate_complete', 'complete')
    atomic_write_text(extended(out / 'manifest.json'), json.dumps(manifest, indent=1, ensure_ascii=False))
    _progress('backup', 'complete', nodes=len(graph['nodes']), relationships=len(graph['relationships']))
    return manifest


# --- restore ------------------------------------------------------------------------------------------------

def require_complete(out, manifest, graph, *, schema_prefix=None):
    """Re-derive recovery requirements from the graph and checkpoint, independent of manifest totals."""
    root = extended(out)
    prefix = schema_prefix or owner.SCHEMA_PREFIX

    def prop(name):
        return f'{prefix}_{name}'

    files = manifest['files']
    target_file = 'projection/' + projection_target.PIN
    if target_file in files:
        expected_id = owner.neo4j_target_id(manifest['neo4j'])
        if json.loads((root / target_file).read_text(encoding='utf-8')) != {'target_id': expected_id}:
            raise SystemExit('backup projection checkpoint belongs to a different Neo4j target')
    edges = [r['props'] for r in graph['relationships'] if r['type'] == 'RELATES_TO']
    claims = [p for p in edges if p.get(prop('logical_id')) and str(p.get(prop('contract'), '')).startswith(f'{prefix}-record')]
    def payload(name):
        if name not in files:
            raise SystemExit(f'incomplete backup: missing {name}')
        return (root / name).read_bytes()
    def rows(name):
        return [json.loads(line) for line in payload(name).splitlines() if line.strip()]
    checkpoint = rows('projection/projected.jsonl') if claims or 'projection/projected.jsonl' in files else []
    refs = {r['ref'] for r in checkpoint} | {p[prop('source_ref')] for p in edges if p.get(prop('source_ref'))}
    if (set(manifest.get('sources', [])) != refs or manifest.get('missing_registry') or
            graph['group'] != manifest.get('group') or counts(graph) != manifest.get('counts')):
        raise SystemExit('incomplete backup: graph, checkpoint and registry source inventory disagree')
    assigned = {}
    required_ledgers = {r['ref'] for r in checkpoint} | {p[prop('source_ref')] for p in claims}
    episodes = {n['uuid'] for n in graph['nodes'] if 'Episodic' in n['labels']}
    committed = {(r['ref'], r['revision']) for r in checkpoint if r.get('status') == 'committed'}
    planned = {(r['ref'], r['revision']) for r in checkpoint if r.get('status') == 'planned'}
    for ref in refs:
        name = f'registry/{digest(ref)[:16]}.jsonl'
        if ref not in required_ledgers and name not in files:
            continue
        ledger = rows(name)
        if not ledger or any(r.get('ref') != ref for r in ledger):
            raise SystemExit(f'incomplete backup: registry identity differs for {ref}')
        # Historical revisions may have a void or merge. Preserve those rows as well.
        for assignment in ledger:
            if assignment['type'] == 'assigned':
                assigned.setdefault((ref, assignment['revision']), set()).update(
                    (r['key'], r['logical']) for r in assignment['records'])
    for entry in committed:
        if entry not in assigned:
            raise SystemExit(f'incomplete backup: committed revision missing from identity registry: {entry}')
    for p in claims:
        ref, revision = p[prop('source_ref')], p[prop('revision')]
        record = p[prop('record_id')].split(':')
        is_committed = bool(p.get(prop('committed')))
        if len(record) != 3 or record[:2] != [digest(ref)[:16], revision[:12]]:
            raise SystemExit(f"incomplete backup: stored claim lacks its checkpoint or identity assignment: {p[prop('record_id')]}")
        if is_committed:
            if ((record[2], p[prop('logical_id')]) not in assigned.get((ref, revision), set()) or
                    (ref, revision) not in committed):
                raise SystemExit(f"incomplete backup: stored claim lacks its checkpoint or identity assignment: {p[prop('record_id')]}")
        elif (ref, revision) not in planned:
            # Uncommitted staged claims left by an interrupted/refused projection never receive an 'assigned' row
            # (complete_identity runs post-commit), but must still trace to a recorded 'planned' checkpoint.
            raise SystemExit(f"incomplete backup: uncommitted claim lacks its planned checkpoint: {p[prop('record_id')]}")
        citations = {e['episode'] for e in json.loads(p.get(prop('evidence')) or '[]') if e.get('episode')}
        if not (set(p.get('episodes') or []) | citations) <= episodes:
            raise SystemExit(f"incomplete backup: missing witness episode for {p[prop('record_id')]}")
    boundary_rel = 'projection/' + ARTIFACT_BOUNDARY_FILE
    waived_revisions = frozenset()
    if boundary_rel in files:
        boundary = load_artifact_boundary(payload(boundary_rel), schema_prefix=prefix)
        waived_revisions = boundary['revisions']
    elif 'artifact_archive_boundary' in manifest:
        raise SystemExit('incomplete backup: manifest names an artifact archive boundary without its sealed file')
    required_revisions = {rev for _, rev in committed} | {
        p[prop('revision')] for p in edges
        if p.get(prop('revision')) and p.get(prop('committed'))
    }
    present_revisions = {
        rel[len('artifacts/'):-len('.json')]
        for rel in files
        if rel.startswith('artifacts/') and rel.endswith('.json')
    }
    if boundary_rel in files:
        expected_waived = sum(
            1 for rev in required_revisions
            if _HEX64.fullmatch(rev) and rev not in present_revisions and rev in waived_revisions
        )
        recorded = manifest.get('artifact_archive_boundary')
        if (not isinstance(recorded, dict)
                or recorded.get('file') != boundary_rel
                or recorded.get('sha256') != files[boundary_rel]['sha256']
                or recorded.get('contract') != boundary['contract']
                or recorded.get('origin_group') != boundary['origin_group']
                or recorded.get('approved_by') != boundary['approved_by']
                or recorded.get('approved_at') != boundary['approved_at']
                or recorded.get('revisions_sha256') != boundary['revisions_sha256']
                or recorded.get('waived_count') != expected_waived):
            raise SystemExit('incomplete backup: artifact archive boundary metadata differs from sealed file')
    for revision in sorted(required_revisions | present_revisions):
        if _HEX64.fullmatch(revision):
            if revision not in present_revisions and revision in waived_revisions:
                continue
            artifact = json.loads(payload(f'artifacts/{revision}.json'))
            if digest(json.dumps(artifact, sort_keys=True)) != revision:
                raise SystemExit(f'incomplete backup: accepted artifact differs from revision {revision}')
    relation_rows = rows('relations/log.jsonl') if 'relations/log.jsonl' in files else []
    if len(relation_rows) != manifest.get('relation_rows', 0):
        raise SystemExit('incomplete backup: relation journal count differs')
    rel_manifest = manifest.get('relation_files')
    for row in relation_rows:
        name = _relation_file_name(row)
        rel_key = 'relations/' + name
        if (rel_key not in files
                and isinstance(rel_manifest, dict)
                and name in rel_manifest
                and rel_manifest[name] is None):
            continue
        if digest(payload(rel_key).decode('utf-8').replace('\r\n', '\n')) != row['digest']:
            raise SystemExit('incomplete backup: reviewed relation decision differs from journal')


def graph_fingerprint(graph):
    """Compare properties and types as well as IDs, independent of label and row order."""
    def fingerprint(row):
        return digest(json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(',', ':')))
    return (graph['group'], sorted(fingerprint(dict(n, labels=sorted(n['labels']))) for n in graph['nodes']),
            sorted(fingerprint(r) for r in graph['relationships']))

def load_backup(out: Path, *, restore_payloads: dict | None = None, already_locked: bool = False) -> tuple[dict, dict]:
    if already_locked:
        return _load_backup_locked(out, restore_payloads=restore_payloads)
    with locked(retention_lock_path(out)):
        return _load_backup_locked(out, restore_payloads=restore_payloads)


def _load_backup_locked(out: Path, *, restore_payloads: dict | None = None) -> tuple[dict, dict]:
    out = ordinary(Path(out))
    manifest = json.loads(extended(out / 'manifest.json').read_text(encoding='utf-8'))
    if manifest.get('format') not in (FORMAT, *LEGACY_FORMATS):
        raise SystemExit('not a Wary Engine backup')
    files = manifest.get('files')
    if not isinstance(files, dict) or 'graph.json' not in files:
        raise SystemExit('backup has no checksum for graph.json')
    root = extended(out)
    for folder in ('projection', 'registry', 'relations'):
        for entry in (root / folder).rglob('*'):
            if entry.is_file() and entry.relative_to(root).as_posix() not in files:
                raise SystemExit(f'backup has no checksum for {entry.relative_to(root).as_posix()}')
    for rel, meta in files.items():
        path = extended(out / rel)
        if path == root or not path.is_relative_to(root) or path.relative_to(root).as_posix() != rel:
            raise SystemExit('backup payload must be inside its backup directory')
        raw = path.read_bytes()
        if len(raw) != meta['bytes'] or sha(raw) != meta['sha256']:
            raise SystemExit(f'checksum mismatch: {rel}')
        if rel == 'graph.json':
            graph = json.loads(raw)
        elif restore_payloads is not None and Path(rel).parts[0] in ('projection', 'registry', 'relations'):
            restore_payloads[rel] = raw
    return manifest, graph


RESTORE_BATCH_SIZE = 1000


def guard(new: str, registry: Path, *, allow_group_migration: bool = False, reuse_registry: bool = False):
    if not allow_group_migration and not new.startswith(owner.DEV_PREFIX):
        raise SystemExit(owner.schema_text('restore writes only to a wary-dev-* group'))
    if registry is None:
        raise SystemExit('restore needs --registry: the identity registry is group-independent')
    if not reuse_registry and extended(registry) in (extended(r) for r in (*PROTECTED_REGISTRIES, effective_registry())):
        raise SystemExit('restore never writes into the production, dev or durable identity registry')


def restore(out: Path, new: str, registry: Path, *, allow_group_migration: bool = False,
            reuse_registry: bool = False) -> dict:
    out, registry = ordinary(Path(out)), ordinary(Path(registry))
    guard(new, registry, allow_group_migration=allow_group_migration, reuse_registry=reuse_registry)
    projection = projection_path(new)
    with locked(projection / 'ingest.lock', timeout=0), locked(retention_lock_path(out)):
        return _restore_locked(out, new, registry, projection, reuse_registry=reuse_registry)


REQUIRED_FULLTEXT_INDEXES = (
    'episode_content',
    'node_name_and_summary',
    'community_name',
    'edge_name_and_fact',
)

REL_WARY_LOGICAL_ID_INDEX = owner.schema_text(
    'CREATE INDEX rel_wary_logical_id IF NOT EXISTS FOR ()-[r:RELATES_TO]-() ON (r.wary_logical_id)'
)

WARY_RANGE_INDEXES = tuple(owner.schema_text(stmt) for stmt in (
    'CREATE INDEX rel_wary_logical_id IF NOT EXISTS FOR ()-[r:RELATES_TO]-() ON (r.wary_logical_id)',
    'CREATE INDEX rel_wary_group_logical IF NOT EXISTS FOR ()-[r:RELATES_TO]-() ON (r.group_id, r.wary_logical_id)',
    'CREATE INDEX rel_wary_group_current IF NOT EXISTS FOR ()-[r:RELATES_TO]-() ON (r.group_id, r.wary_current, r.wary_committed)',
    'CREATE INDEX rel_wary_group_source IF NOT EXISTS FOR ()-[r:RELATES_TO]-() ON (r.group_id, r.wary_source_ref)',
    'CREATE INDEX ep_wary_group_source IF NOT EXISTS FOR (e:Episodic) ON (e.group_id, e.wary_source_ref)',
    'CREATE INDEX ep_wary_group_committed IF NOT EXISTS FOR (e:Episodic) ON (e.group_id, e.wary_committed, e.wary_screen_status)',
    'CREATE INDEX entity_wary_group_contract IF NOT EXISTS FOR (n:Entity) ON (n.group_id, n.wary_contract)',
))


def claim_fact_embedding_vector_index(dimensions: int) -> str:
    dim = int(dimensions)
    if dim <= 0:
        raise ValueError(f'Invalid embedding dimensions: {dimensions!r}')
    return (
        'CREATE VECTOR INDEX claim_fact_embedding IF NOT EXISTS '
        'FOR ()-[r:RELATES_TO]-() ON (r.fact_embedding) '
        f"OPTIONS {{indexConfig: {{`vector.dimensions`: {dim}, `vector.similarity_function`: 'cosine'}}}}"
    )


def entity_name_embedding_vector_index(dimensions: int) -> str:
    dim = int(dimensions)
    if dim <= 0:
        raise ValueError(f'Invalid embedding dimensions: {dimensions!r}')
    return (
        'CREATE VECTOR INDEX entity_name_embedding IF NOT EXISTS '
        'FOR (n:Entity) ON (n.name_embedding) '
        f"OPTIONS {{indexConfig: {{`vector.dimensions`: {dim}, `vector.similarity_function`: 'cosine'}}}}"
    )


def ensure_indexes(session, *, embedding_dim: int | None = None) -> None:
    """Create bundled Graphiti range/fulltext indexes and Wary indexes if absent (safe on blank Neo4j DBs)."""
    from graphiti_core import graph_queries
    from graphiti_core.driver.driver import GraphProvider

    statements = [
        *graph_queries.get_range_indices(GraphProvider.NEO4J),
        *graph_queries.get_fulltext_indices(GraphProvider.NEO4J),
        *WARY_RANGE_INDEXES,
    ]
    if isinstance(embedding_dim, int) and embedding_dim > 0:
        statements.append(claim_fact_embedding_vector_index(embedding_dim))
        statements.append(entity_name_embedding_vector_index(embedding_dim))
    for cypher in statements:
        session.run(cypher).consume()


def _create_graphiti_indexes(session, *, embedding_dim: int | None = None) -> None:
    """Create bundled Graphiti range and fulltext indexes (plus Wary relationship indexes) if absent."""
    ensure_indexes(session, embedding_dim=embedding_dim)


def _await_graphiti_indexes(session, *, timeout_seconds: int = 300) -> list[str]:
    """Wait for Neo4j indexes to populate and verify all required Graphiti fulltext indexes are ONLINE."""
    session.run('CALL db.awaitIndexes($timeout)', timeout=int(timeout_seconds)).consume()
    rows = session.run('SHOW INDEXES YIELD name, state, type RETURN name, state, type').data()
    by_name = {row['name']: row for row in rows if isinstance(row, dict) and row.get('name')}
    missing = [name for name in REQUIRED_FULLTEXT_INDEXES if name not in by_name]
    not_online = [
        f"{name}:{by_name[name].get('state')}"
        for name in REQUIRED_FULLTEXT_INDEXES
        if name in by_name and by_name[name].get('state') != 'ONLINE'
    ]
    if missing or not_online:
        detail = []
        if missing:
            detail.append('missing=' + ','.join(missing))
        if not_online:
            detail.append('not_online=' + ','.join(not_online))
        raise RuntimeError('Required Graphiti indexes are not ready after restore: ' + '; '.join(detail))
    return sorted(REQUIRED_FULLTEXT_INDEXES)


def _cleanup_partial_restore(session, new: str) -> None:
    """Remove any partially written target group after an aborted batched restore."""
    try:
        session.run('MATCH (n {group_id: $g}) CALL (n) { DETACH DELETE n } IN TRANSACTIONS OF 2000 ROWS', g=new).consume()
    except Exception:
        try:
            session.run('MATCH (n {group_id: $g}) DETACH DELETE n', g=new).consume()
        except Exception:
            pass


def _restore_locked(out: Path, new: str, registry: Path, projection: Path, *,
                    reuse_registry: bool = False) -> dict:
    payloads = {}
    manifest, graph = _load_backup_locked(out, restore_payloads=payloads)
    require_complete(out, manifest, graph)
    for n in graph['nodes']:
        if not n['labels'] or any(not re.fullmatch('[A-Za-z_][A-Za-z0-9_]*', label) for label in n['labels']):
            raise SystemExit('restore requires simple Neo4j node label identifiers')
    if any(not re.fullmatch('[A-Za-z_][A-Za-z0-9_]*', r['type']) for r in graph['relationships']):
        raise SystemExit('restore requires simple Neo4j relationship type identifiers')
    table, how = remap_table(graph, new)
    target = remapped(graph, new, table)
    # Refuse anything that would land on existing state.
    target_id = owner.neo4j_target_id()
    projection_target.matches(projection, target_id)
    if any(p.name not in ('ingest.lock', projection_target.PIN) for p in extended(projection).iterdir()):
        raise SystemExit(f'{projection} exists')
    registry_rows = {Path(rel).name: raw for rel, raw in payloads.items()
                     if Path(rel).parent == Path('registry') and Path(rel).suffix == '.jsonl'}
    if reuse_registry:
        mismatched = [
            name for name, raw in registry_rows.items()
            if not extended(registry / name).is_file() or extended(registry / name).read_bytes() != raw
        ]
        if mismatched:
            raise SystemExit(f'reuse-registry requires identical existing ledgers in {registry}: {mismatched[:5]}')
    else:
        clash = [name for name in registry_rows if extended(registry / name).exists()]
        if clash:
            raise SystemExit(f'registry files already in {registry}: {clash}')
    d = driver()
    db = owner.neo4j_settings()['database']
    try:
        with d.session(database=db) as s:
            if s.run('MATCH (n {group_id: $g}) RETURN count(n) AS c', g=new).single()['c'] or \
                    s.run('MATCH ()-[r {group_id: $g}]->() RETURN count(r) AS c', g=new).single()['c']:
                raise SystemExit(f'group {new} is not empty')
            taken = s.run('MATCH (n) WHERE n.uuid IN $u RETURN count(n) AS c', u=list(table.values())).single()['c']
            taken += s.run('MATCH ()-[r]->() WHERE r.uuid IN $u RETURN count(r) AS c', u=list(table.values())).single()['c']
            if taken:
                raise SystemExit(f'{taken} remapped uuids already exist in the database')

            projection_target.bind(projection, target_id)
            by_labels = {}
            for n in target['nodes']:
                by_labels.setdefault(tuple(n['labels']), []).append(n)
            # Endpoints are matched under their first label, so the uuid range indexes serve the lookup.
            first = {n['uuid']: n['labels'][0] for n in target['nodes']}
            by_type = {}
            for r in target['relationships']:
                by_type.setdefault((r['type'], first[r['start']], first[r['end']]), []).append(r)

            restored_dim = None
            for r in target['relationships']:
                vec = r['props'].get('fact_embedding')
                if isinstance(vec, list) and len(vec) > 0:
                    restored_dim = len(vec)
                    break
            _create_graphiti_indexes(s, embedding_dim=restored_dim)
            try:
                for labels, nodes in by_labels.items():
                    label = ':'.join(f'`{x}`' for x in labels)
                    node_query = (f'UNWIND $rows AS row CREATE (n:{label}) SET n = row.props '
                                  + TEMPORAL_SET.format(v='n')
                                  + 'WITH n, row UNWIND row.vectors AS kv '
                                  'CALL db.create.setNodeVectorProperty(n, kv[0], kv[1])')
                    for i in range(0, len(nodes), RESTORE_BATCH_SIZE):
                        batch = [split(n['props']) for n in nodes[i:i + RESTORE_BATCH_SIZE]]
                        s.execute_write(lambda t, q=node_query, b=batch: t.run(q, rows=b).consume())
                for (kind, a_label, b_label), rels in by_type.items():
                    rel_query = (f'UNWIND $rows AS row MATCH (a:`{a_label}` {{uuid: row.start, group_id: $g}}), '
                                 f'(b:`{b_label}` {{uuid: row.end, group_id: $g}}) CREATE (a)-[r:`{kind}`]->(b) SET r = row.props '
                                 + TEMPORAL_SET.format(v='r')
                                 + 'WITH r, row UNWIND row.vectors AS kv '
                                 'CALL db.create.setRelationshipVectorProperty(r, kv[0], kv[1])')
                    for i in range(0, len(rels), RESTORE_BATCH_SIZE):
                        batch = [dict(split(r['props']), start=r['start'], end=r['end'])
                                 for r in rels[i:i + RESTORE_BATCH_SIZE]]

                        def write_rels(t, q=rel_query, b=batch, k=kind):
                            result = t.run(q, rows=b, g=new).consume()
                            made = result.counters.relationships_created
                            if made != len(b):
                                raise RuntimeError(f'{k}: created {made} of {len(b)}')

                        s.execute_write(write_rels)
                indexes_ready = _await_graphiti_indexes(s)
            except Exception:
                _cleanup_partial_restore(s, new)
                raise

            # Write companion disk state while the Neo4j session is still open so any disk failure rolls back Neo4j too.
            written_files: list[Path] = []
            try:
                for rel, raw in payloads.items():
                    if Path(rel).parent == Path('projection') and Path(rel).name not in ('ingest.lock', projection_target.PIN):
                        dst = extended(projection / Path(rel).name)
                        atomic_write_bytes(dst, raw)
                        written_files.append(dst)
                if not reuse_registry:
                    extended(registry).mkdir(parents=True, exist_ok=True)
                    for name, raw in registry_rows.items():
                        dst = extended(registry / name)
                        atomic_write_bytes(dst, raw)
                        written_files.append(dst)
                relations_written = 0
                if 'relations/log.jsonl' in payloads:
                    restored = out / 'restored' / new
                    extended(restored).mkdir(parents=True, exist_ok=True)
                    rows = []
                    for line in payloads['relations/log.jsonl'].splitlines():
                        if not line.strip():
                            continue
                        row = json.loads(line)
                        name = _relation_file_name(row)
                        original_source = row['source']
                        copy = payloads.get(f'relations/{name}')
                        if copy is not None:
                            dst = extended(restored / name)
                            atomic_write_bytes(dst, copy)
                            written_files.append(dst)
                            row = dict(row, source=str((restored / name).resolve()))
                        rows.append(dict(row, group=new, restored_from=dict(group=manifest['group'], backup=str(out.resolve()),
                                                                             source=original_source)))
                    log = relation_log()
                    with relation_log_lock(log), extended(log).open('a', encoding='utf-8') as stream:
                        for row in rows:
                            stream.write(json.dumps(row) + '\n')
                    relations_written = len(rows)
            except Exception:
                for dst in reversed(written_files):
                    try:
                        dst.unlink(missing_ok=True)
                    except OSError:
                        pass
                _cleanup_partial_restore(s, new)
                raise
    finally:
        d.close()
    result = dict(group=new, from_group=manifest['group'], remap=dict(sorted(how.items())),
                  counts=counts(target), registry=str(registry), registry_files=len(list(paths(registry, '*.jsonl'))),
                  projection=str(projection), target_id=target_id, relation_rows=relations_written,
                  indexes_ready=indexes_ready)
    atomic_write_text(extended(out / f'restore-{new}.json'), json.dumps(dict(result, table=table), indent=1))
    return result


# --- verify -------------------------------------------------------------------------------------------------

def evidence_without_graph_locations(text, kind):
    if not isinstance(text, str):
        return text
    try:
        payload = json.loads(text)
    except ValueError:
        return text
    map_evidence(payload, kind, lambda _: '')
    return payload


def changed_original_evidence(source, restored):
    """Compare original dialogue and decoded evidence directly, independent of remapped properties."""
    original, actual = source['props'], restored['props']
    if 'Episodic' in source.get('labels', ()) and original.get('content') != actual.get('content'):
        yield 'content'
    if source.get('type') == 'RELATES_TO':
        for kind in EVIDENCE_FIELDS:
            key = owner.prop(kind)
            if evidence_without_graph_locations(original.get(key), kind) != \
                    evidence_without_graph_locations(actual.get(key), kind):
                yield key


def verify(out: Path, new: str, registry: Path) -> dict:
    """Parity of a restored group with its backup: counts, record state, and every property after the uuid map."""
    with locked(retention_lock_path(out)):
        return _verify_locked(out, new, registry)


def _verify_locked(out: Path, new: str, registry: Path) -> dict:
    projection_path(new)
    out = ordinary(Path(out))
    manifest, graph = _load_backup_locked(out)
    require_complete(out, manifest, graph)
    restored = json.loads(extended(out / f'restore-{new}.json').read_text(encoding='utf-8'))
    table = restored['table']
    if table != remap_table(graph, new)[0]:
        raise SystemExit('restore identity map differs from the verified backup')
    d = driver()
    db = owner.neo4j_settings()['database']
    try:
        with d.session(database=db, default_access_mode='READ') as s:
            live = export(s, new)
    finally:
        d.close()
    expected = remapped(graph, new, table)
    key_n = lambda n: n['uuid']  # noqa: E731
    key_r = lambda r: (r['type'], r['props'].get('uuid') or '', r['start'], r['end'])  # noqa: E731
    exp_nodes = {key_n(n): n for n in expected['nodes']}
    live_nodes = {key_n(n): n for n in live['nodes']}
    exp_rels = {key_r(r): r for r in expected['relationships']}
    live_rels = {key_r(r): r for r in live['relationships']}
    original_nodes = {key_n(after): before for before, after in zip(graph['nodes'], expected['nodes'])}
    original_rels = {key_r(after): before for before, after in zip(graph['relationships'], expected['relationships'])}
    diffs = []
    for name, exp, got, original in (('node', exp_nodes, live_nodes, original_nodes),
                                     ('relationship', exp_rels, live_rels, original_rels)):
        for k in exp.keys() ^ got.keys():
            diffs.append(f'{name} only in {"backup" if k in exp else "restore"}: {k}')
        for k in exp.keys() & got.keys():
            a, b = exp[k], got[k]
            evidence_diffs = set(changed_original_evidence(original[k], b))
            for field in ('labels', 'props', 'types'):
                if field == 'labels' and sorted(a.get(field, ())) == sorted(b.get(field, ())):
                    continue
                bad = evidence_diffs if field == 'props' else set()
                if field in a and a[field] != b[field]:
                    if isinstance(a[field], dict):
                        keys = a[field].keys() | b[field].keys()
                        bad.update(x for x in keys if x not in a[field] or x not in b[field]
                                   or a[field][x] != b[field][x])
                    else:
                        bad.add(field)
                if bad:
                    diffs.append(f'{name} {k} {field} differs: {sorted(bad)[:5]}')
    leaked = old_graph_references(live, table)
    reached = []
    for fb in manifest['feedback']:
        logical = registry_logical(fb['record'], registry) if fb['record'].count(':') == 2 else fb.get('logical')
        reached.append(dict(record=fb['record'], logical=logical,
                            in_restored=any((logical and r['props'].get(owner.prop('logical_id')) == logical)
                                            or (fb.get('record') and r['props'].get(owner.prop('record_id')) == fb.get('record'))
                                            for r in live['relationships'])))
    state_diffs = []
    target_id = owner.neo4j_target_id()
    if 'target_id' in restored and (restored['target_id'] != target_id or
                                   not projection_target.matches(projection_path(new), target_id)):
        state_diffs.append('projection/' + projection_target.PIN)
    for rel, meta in manifest['files'].items():
        if rel == 'projection/' + projection_target.PIN:
            continue
        prefix = Path(rel).parent
        if prefix in (Path('registry'), Path('projection')):
            actual = extended((registry if prefix == Path('registry') else projection_path(new)) / Path(rel).name)
            if not actual.exists() or sha(actual.read_bytes()) != meta['sha256']:
                state_diffs.append(rel)
    expected_relations = []
    if 'relations/log.jsonl' in manifest['files']:
        rel_manifest = manifest.get('relation_files') or {}
        for line in extended(out / 'relations/log.jsonl').read_bytes().splitlines():
            row = json.loads(line)
            name = _relation_file_name(row)
            rel_key = 'relations/' + name
            if rel_key in manifest['files']:
                raw = extended(out / 'relations' / name).read_bytes()
                destination = out / 'restored' / new / name
                if not extended(destination).is_file() or extended(destination).read_bytes() != raw:
                    state_diffs.append(rel_key)
                row = dict(row, group=new, source=str(destination.resolve()))
            elif name in rel_manifest and rel_manifest[name] is None:
                row = dict(row, group=new)
            else:
                state_diffs.append(rel_key)
                row = dict(row, group=new)
            expected_relations.append(row)
    journal = extended(relation_log())
    restored_rows = [] if not journal.is_file() else [
        {k: v for k, v in row.items() if k != 'restored_from'}
        for line in journal.read_bytes().splitlines() if line.strip() for row in [json.loads(line)] if row.get('group') == new]
    if restored_rows != expected_relations:
        state_diffs.append('relations/log.jsonl')
    record_state_equal = record_state(expected) == record_state(live)
    return dict(counts_backup=counts(graph), counts_restored=counts(live), counts_equal=counts(graph) == counts(live),
                record_state_equal=record_state_equal, record_edges=len(record_state(live)),
                property_diffs=diffs[:20], property_diff_count=len(diffs), old_uuids_left=len(leaked),
                state_diffs=state_diffs, feedback=reached, parity=(not state_diffs and not diffs and not leaked and
                    counts(graph) == counts(live) and record_state_equal and
                    all(r['in_restored'] for r in reached)))


def drop(new: str) -> dict:
    if not new.startswith(owner.DEV_PREFIX):
        raise SystemExit(owner.schema_text('drop removes only wary-dev-* groups'))
    projection = projection_path(new)
    with locked(projection / 'ingest.lock', timeout=0):
        return _drop_locked(new, projection)


def group_counts(session, group: str) -> dict:
    nodes = session.run('MATCH (n {group_id: $g}) RETURN count(n) AS c', g=group).single()['c']
    rels = session.run('MATCH ()-[r]->() WHERE r.group_id = $g RETURN count(r) AS c', g=group).single()['c']
    crossing = session.run('MATCH (a)-[r]->(b) WHERE (a.group_id = $g OR b.group_id = $g OR r.group_id = $g) '
                           'AND (a.group_id IS NULL OR b.group_id IS NULL OR a.group_id <> $g OR b.group_id <> $g '
                           'OR r.group_id <> $g) RETURN count(r) AS c', g=group).single()['c']
    return dict(nodes=nodes, relationships=rels, crossing=crossing)


def delete_group_tx(tx, group: str) -> dict:
    before = group_counts(tx, group)
    if before['crossing']:
        raise RuntimeError(f"{before['crossing']} relationships cross out of {group}; nothing deleted")
    tx.run('MATCH ()-[r]->() WHERE r.group_id = $g DELETE r', g=group).consume()
    tx.run('MATCH (n {group_id: $g}) DETACH DELETE n', g=group).consume()
    after = group_counts(tx, group)
    if after['nodes'] or after['relationships']:
        raise RuntimeError(f'{group} is not empty after the delete; rolling back')
    return before


def delete_group_session(session, group: str, *, checkpoint=None, batch_size: int = 2000) -> dict:
    """Chunked group delete under ingest.lock so large groups do not exhaust Neo4j transaction heap."""
    if checkpoint is not None:
        if graph_fingerprint(session.execute_read(export, group)) != checkpoint:
            raise SystemExit('live graph changed after backup; take a fresh backup before reset')
    before = group_counts(session, group)
    if before['crossing']:
        raise RuntimeError(f"{before['crossing']} relationships cross out of {group}; nothing deleted")
    size = max(1, int(batch_size))
    mutated = False
    try:
        session.run(
            f'MATCH ()-[r]->() WHERE r.group_id = $g CALL (r) {{ DELETE r }} IN TRANSACTIONS OF {size} ROWS',
            g=group,
        ).consume()
        mutated = True
        session.run(
            f'MATCH (n {{group_id: $g}}) CALL (n) {{ DETACH DELETE n }} IN TRANSACTIONS OF {size} ROWS',
            g=group,
        ).consume()
        after = group_counts(session, group)
        if after['nodes'] or after['relationships']:
            raise RuntimeError(f'{group} is not empty after batched delete')
        return before
    except Exception as exc:
        if mutated:
            raise
        if isinstance(exc, (RuntimeError, SystemExit)) and ('not empty' in str(exc) or 'cross out' in str(exc)):
            raise
        # Only fall back before any mutation when a mock session or older Cypher parser rejects `CALL (x) { ... } IN TRANSACTIONS`.
        code = str(getattr(exc, 'code', '') or '')
        msg = str(exc).lower()
        is_syntax_or_mock = (
            'SyntaxError' in code
            or 'syntax' in msg
            or 'in transactions' in msg
            or isinstance(exc, (NotImplementedError, AttributeError, KeyError, TypeError))
        )
        if not is_syntax_or_mock:
            raise
        return session.execute_write(delete_group_tx, group)


def _drop_locked(new: str, projection: Path) -> dict:
    projection_target.check(projection, owner.neo4j_settings())
    d = driver()
    db = owner.neo4j_settings()['database']
    try:
        with d.session(database=db) as s:
            before = delete_group_session(s, new)
    finally:
        d.close()
    for child in extended(projection).iterdir():
        if child.name == 'ingest.lock':
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()
    return dict(group=new, nodes_deleted=before['nodes'], relationships_deleted=before['relationships'],
                projection_removed=str(projection))


def main(argv):
    try:
        import wary.graph.backup_retention as retention
    except ModuleNotFoundError as exc:
        if exc.name != 'wary.graph.backup_retention':
            raise
        retention = None

    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest='cmd', required=True)
    b = sub.add_parser('backup')
    b.add_argument('group')
    b.add_argument('out', type=Path, nargs='?')
    b.add_argument('--registry', type=Path)
    b.add_argument('--run', action='append', type=Path, default=[],
                   help='Also look for accepted artifacts in this ingest run directory (repeatable)')
    b.set_defaults(reuse_if_current=False, max_age_hours=None)
    if retention is not None:
        b.add_argument('--reuse-if-current', action='store_true')
        b.add_argument('--max-age-hours', type=float)
    for name in ('restore', 'verify'):
        r = sub.add_parser(name)
        r.add_argument('out', type=Path)
        r.add_argument('new_group')
        r.add_argument('--registry', type=Path, required=True)
        if name == 'restore':
            r.add_argument('--allow-group-migration', action='store_true',
                           help='Explicitly allow restoring into a non-dev target group (e.g. group migration)')
            r.add_argument('--reuse-registry', action='store_true',
                           help='Verify and reuse existing identical ledgers in --registry without writing to it')
    x = sub.add_parser('drop')
    x.add_argument('new_group')
    if retention is not None:
        inventory = sub.add_parser('inventory')
        expiry = sub.add_parser('expire')
        for command in (inventory, expiry):
            command.add_argument('--backups-root', type=Path, default=retention.BACKUPS_ROOT)
            command.add_argument('--runs-root', type=Path)
            command.add_argument('--state-root', type=Path)
            command.add_argument('--milestones', type=Path)
            command.add_argument('--report-dir', type=Path)
        expiry_mode = expiry.add_mutually_exclusive_group()
        expiry_mode.add_argument('--dry-run', action='store_true')
        expiry_mode.add_argument('--apply', action='store_true')
        expiry.add_argument('--confirm-name', action='append', dest='confirm_names')
        reuse = sub.add_parser('reuse-check')
        reuse.add_argument('group')
        reuse.add_argument('--backups-root', type=Path, default=retention.BACKUPS_ROOT)
        reuse.add_argument('--registry', type=Path)
        reuse.add_argument('--boundary-json', type=Path)
        reuse.add_argument('--max-age-hours', type=float)
        reuse.add_argument('--require-sha-verify', action='store_true')
        reuse.add_argument('--pinned-backup', type=Path)
        reuse.add_argument('--pinned-manifest-sha256')
        milestone = sub.add_parser('milestone')
        milestone.add_argument('--backups-root', type=Path, default=retention.BACKUPS_ROOT)
        milestone.add_argument('--milestones', type=Path)
        milestone_commands = milestone.add_subparsers(dest='milestone_cmd', required=True)
        milestone_commands.add_parser('list')
        add = milestone_commands.add_parser('add')
        add.add_argument('backup_name')
        add.add_argument('milestone_name')
        add.add_argument('--reason', required=True)
        add.add_argument('--retention-decision', default='retain_indefinitely')
        add.add_argument('--designated-by', required=True)
        remove = milestone_commands.add_parser('remove')
        remove.add_argument('backup_name')
    args = ap.parse_args(argv)
    if args.cmd == 'backup':
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
        dest = args.out or ROOT / 'data/backups' / f'{projection_path(args.group).name}-{stamp}'
        if args.max_age_hours is not None and not args.reuse_if_current:
            ap.error('--max-age-hours requires --reuse-if-current')
        m = backup(args.group, dest, args.registry, reuse_if_current=args.reuse_if_current,
                   max_age_hours=args.max_age_hours, runs=args.run)
        if m.get('reused'):
            result = m
        else:
            result = {k: v for k, v in m.items() if k != 'files'}
            result['bytes'] = sum(f['bytes'] for f in m['files'].values())
            result['backup'] = str(dest.resolve())
    elif args.cmd == 'restore':
        result = restore(args.out, args.new_group, args.registry,
                         allow_group_migration=args.allow_group_migration,
                         reuse_registry=args.reuse_registry)
    elif args.cmd == 'verify':
        result = verify(args.out, args.new_group, args.registry)
    elif args.cmd == 'drop':
        result = drop(args.new_group)
    elif args.cmd in ('inventory', 'expire'):
        options = dict(runs_root=args.runs_root, state_root=args.state_root, milestones=args.milestones)
        if args.cmd == 'inventory':
            receipt = retention.plan_retention(args.backups_root, **options)
            report_dir = args.report_dir or retention.default_report_dir(args.runs_root or args.backups_root.parent / 'runs')
            retention.write_report(report_dir, receipt)
            result = dict(mode=receipt['mode'], report_dir=str(report_dir.resolve()),
                          deleted_count=receipt['deleted_count'], totals=receipt['totals'])
        else:
            result = retention.expire_backups(args.backups_root, apply=args.apply, confirm_names=args.confirm_names,
                                             report_dir=args.report_dir, **options)
    elif args.cmd == 'reuse-check':
        pinned = None
        if args.pinned_backup or args.pinned_manifest_sha256:
            if not args.pinned_backup or not args.pinned_manifest_sha256:
                ap.error('--pinned-backup and --pinned-manifest-sha256 must be supplied together')
            pinned = dict(path=args.pinned_backup, manifest_sha256=args.pinned_manifest_sha256)
        exclusion = retention_root_lock(args.backups_root)
        if args.boundary_json or pinned:
            boundary = json.loads(args.boundary_json.read_bytes()) if args.boundary_json else None
            with locked(exclusion):
                result = retention.find_reusable_backup(args.backups_root, args.group, live_boundary=boundary,
                    max_age_hours=args.max_age_hours, pinned_backup=pinned, require_sha_verify=args.require_sha_verify)
        else:
            registry = effective_registry(args.registry)
            with locked(projection_path(args.group) / 'ingest.lock', timeout=0), locked(exclusion), relation_log_lock(relation_log()):
                boundary, _ = _live_boundary(args.group, registry)
                result = retention.find_reusable_backup(args.backups_root, args.group, live_boundary=boundary,
                    max_age_hours=args.max_age_hours, require_sha_verify=args.require_sha_verify)
    else:
        path = args.milestones or args.backups_root.parent / 'state' / retention.MILESTONES.name
        if args.milestone_cmd == 'list':
            result = retention.list_milestones(path)
        elif args.milestone_cmd == 'add':
            result = retention.mark_milestone(args.backup_name, args.milestone_name, args.reason,
                args.retention_decision, designated_by=args.designated_by, milestones=path, backups_root=args.backups_root)
        else:
            entry = retention.unmark_milestone(args.backup_name, milestones=path, backups_root=args.backups_root)
            result = dict(removed=entry)
    print(json.dumps(result, indent=1, ensure_ascii=False))
    if (args.cmd == 'verify' and not result['parity']) or (args.cmd == 'expire' and result.get('refused')):
        return 2
    return 0


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure') and (getattr(sys.stdout, 'encoding', '') or '').lower().replace('_', '').replace('-', '') != 'utf8':
        sys.stdout.reconfigure(encoding='utf-8', errors=getattr(sys.stdout, 'errors', None))
    raise SystemExit(main(sys.argv[1:]))
