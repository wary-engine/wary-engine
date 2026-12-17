"""Inspect and retire logical group backups using the restore contract and recovery pins."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
from tempfile import NamedTemporaryFile

from wary.graph import backup as bk
from wary.intake.process_lock import locked

BACKUPS_ROOT = bk.BACKUPS_ROOT
RUNS_ROOT = bk.ROOT / 'data/runs'
STATE_ROOT = bk.ROOT / 'data/state'
MILESTONES = STATE_ROOT / 'backup-milestones.json'
LOCK_NAME = bk.RETENTION_LOCK_NAME
SHA256 = re.compile(r'[0-9a-f]{64}\Z')
METADATA_LIMIT = 64 * 1024 * 1024  # Bound individual operational JSON reads, including staged plans.
LARGE_METADATA_LIMIT = 512 * 1024 * 1024  # Oversized recovery metadata is swept in bounded chunks.
PIN_SCAN_CHUNK = 4 * 1024 * 1024
ASCII_JSON_ESCAPE = re.compile(rb'\\u00([0-7][0-9a-fA-F])')
SCAN_FILE_LIMIT = 50_000  # Bound the number of operational JSON documents examined per inventory.
GRAPH_CHUNK = 256 * 1024
GRAPH_ROW_LIMIT = 32 * 1024 * 1024  # Maximum decoded characters buffered for one graph row.
BACKUP_FIELDS = {
    'backup', 'backups', 'backup_dir', 'backup_path', 'backup_name', 'backup_manifest',
    'backup_pins', 'existing_backup', 'logical_backup', 'logical_backups', 'pinned_backup',
    'recovery_backup', 'rollback_backup', 'rollback_backup_dir', 'source_backup', 'pre_apply_backup',
}
OPERATIONAL_JSON = re.compile(r'(?:^|[-_])(receipt|manifest|latest|rollback|recovery|plan|summary|applied|status|pins?|backups?|active|runs?|reconciliation|workspace)(?:[-_]|$)', re.I)
COMPANION_FIELDS = {'registry': 'registry_digest', 'projection': 'projection_digest', 'relations': 'relation_log_digest'}
BOUNDARY_FIELDS = ('counts', 'records', 'logical_ids', 'graph_fingerprint', *COMPANION_FIELDS.values())
VERIFY_ERRORS = (OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError, SystemExit)


def _timestamp(value):
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError('backup timestamp must include a UTC offset')
    return parsed.astimezone(timezone.utc)


def _read_metadata(path):
    with path.open('rb') as stream:
        size = os.fstat(stream.fileno()).st_size
        if size > METADATA_LIMIT:
            raise ValueError('operational JSON exceeds 64 MiB')
        raw = stream.read(size + 1)
    if len(raw) != size:
        raise ValueError('operational metadata changed during read')
    return raw


def _json_digest(value):
    return bk.digest(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':')))


def _redirected(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _walk_error(error):
    raise error


def _tree(path):
    """Stat regular files without following symlinks or NTFS junctions."""
    if _redirected(path.lstat()):
        raise ValueError('redirected backup entry')
    files = {}
    for folder, dirs, names in os.walk(path, onerror=_walk_error):
        for name in sorted(dirs + names):
            item = Path(folder) / name
            info = item.lstat()
            if _redirected(info) or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                raise ValueError(f'non-regular or redirected backup entry: {item.relative_to(path)}')
            if stat.S_ISREG(info.st_mode):
                files[item.relative_to(path).as_posix()] = info
    return files


def _reclaimable(files):
    by_inode = Counter((row.st_dev, row.st_ino) for row in files.values() if row.st_ino)
    return sum(size for _, size in {
        ((row.st_dev, row.st_ino), row.st_size) for row in files.values()
        if row.st_ino and row.st_nlink == by_inode[row.st_dev, row.st_ino]
    })


def _physical_file(rel):
    name = PurePosixPath(rel).name.lower()
    return name.endswith(('.dump', '.backup')) or name.startswith('neostore')


def _schema(format_name):
    if not isinstance(format_name, str):
        raise ValueError('unrecognized backup manifest format')
    if format_name in (bk.FORMAT, *bk.LEGACY_FORMATS):
        return format_name.split('-', 1)[0]
    match = re.fullmatch(r'([a-z][a-z0-9]{1,15})-backup(?:-1)?', format_name)
    if match is None:
        raise ValueError('unrecognized backup manifest format')
    return match.group(1)


def _manifest_boundary(manifest):
    files = manifest['files']
    companion = {
        key: _json_digest({name: meta['sha256'] for name, meta in files.items() if name.startswith(f'{folder}/')
                           and (folder != 'relations' or name == 'relations/log.jsonl')})
        for folder, key in COMPANION_FIELDS.items()
    }
    return dict(counts=manifest['counts'], records=manifest['records'], logical_ids=manifest['logical_ids'],
                graph_fingerprint=files['graph.json']['sha256'], **companion,
                reviewed_relations_digest=_json_digest({name: meta['sha256'] for name, meta in files.items()
                    if name.startswith('relations/') and name != 'relations/log.jsonl'}),
                feedback_digest=_json_digest({name: meta['sha256'] for name, meta in files.items()
                    if name.startswith('feedback/')}))


def _validate_manifest(manifest, files):
    _schema(manifest.get('format'))
    _timestamp(manifest['created_at'])
    neo = manifest.get('neo4j', {})
    for field, value in (('group', manifest.get('group')), ('neo4j.uri', neo.get('uri')),
                         ('neo4j.database', neo.get('database')), ('purpose', manifest.get('purpose', 'group_restore'))):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f'missing or invalid {field}')
    counts = manifest['counts']
    if (not all(isinstance(counts.get(key), dict) for key in ('nodes', 'relationships')) or
            not all(type(n) is int and n >= 0 for subset in counts.values() for n in subset.values()) or
            not sum(counts['nodes'].values())):
        raise ValueError('invalid node or relationship totals')
    for field in ('records', 'logical_ids', 'relation_rows'):
        if type(manifest[field]) is not int or manifest[field] < 0:
            raise ValueError(f'invalid {field} total')
    refs = manifest['sources']
    if not isinstance(refs, list) or not all(isinstance(ref, str) for ref in refs) or len(set(refs)) != len(refs):
        raise ValueError('invalid source inventory')
    if manifest.get('missing_registry'):
        raise ValueError('manifest records missing registry ledgers')
    contents = manifest['files']
    if not isinstance(contents, dict) or 'graph.json' not in contents:
        raise ValueError('manifest has no graph checksum')
    for rel, meta in contents.items():
        # Exact paths from the no-follow walk exclude traversals and aliases.
        if rel not in files or rel == 'manifest.json':
            raise ValueError(f'missing or invalid manifest payload: {rel}')
        if (type(meta['bytes']) is not int or not SHA256.fullmatch(meta['sha256']) or
                files[rel].st_size != meta['bytes']):
            raise ValueError(f'invalid manifest size or SHA-256: {rel}')
    for rel in files.keys() - contents.keys():
        if rel.startswith(('projection/', 'registry/', 'relations/', 'artifacts/', 'feedback/')):
            raise ValueError(f'payload has no manifest checksum: {rel}')
        if rel != 'manifest.json' and not (rel.startswith('restored/') or
                                           re.fullmatch(r'restore-[^/]+\.json', rel)):
            raise ValueError(f'unrecognized file beside manifest payloads: {rel}')
    if manifest['relation_rows'] and 'relations/log.jsonl' not in contents:
        raise ValueError('missing relation log')
    for feedback in manifest['feedback']:
        if f"feedback/{feedback['file']}" not in contents:
            raise ValueError('missing referenced feedback file')


def _inspect(path):
    row = dict(name=path.name, path=str(path), kind='unresolved', verification=None, detail=None,
               total_bytes=None, file_count=None, unshared_bytes=None)
    manifest = None
    files = {}
    try:
        entry = bk.extended(path.parent) / path.name
        info = entry.lstat()
        if _redirected(info):
            raise ValueError('redirected backup entry')
        if not stat.S_ISDIR(info.st_mode):
            if stat.S_ISREG(info.st_mode):
                row.update(total_bytes=info.st_size, file_count=1)
                if _physical_file(path.name):
                    row.update(kind='physical_recovery_set', detail='physical recovery payload')
                    return row, manifest, files
            raise ValueError('backup entry is not a directory')
        files = _tree(entry)
        row.update(total_bytes=sum(info.st_size for info in files.values()), file_count=len(files),
                   unshared_bytes=_reclaimable(files))
        if physical := next((rel for rel in files if _physical_file(rel)), None):
            row.update(kind='physical_recovery_set', detail=physical)
        if 'manifest.json' not in files:
            if physical:
                return row, manifest, files
            raise ValueError('no completion manifest')
        raw = _read_metadata(bk.extended(path) / 'manifest.json')
        manifest = json.loads(raw)
        sources = manifest.get('sources')
        row.update({key: manifest.get(key) for key in ('format', 'group', 'created_at', 'neo4j', 'counts', 'records', 'logical_ids')},
                   source_count=len(sources) if isinstance(sources, list) else None,
                   purpose=manifest.get('purpose', 'group_restore'), manifest_sha256=bk.sha(raw))
        if physical:
            return row, manifest, files
        if manifest.get('known_preexisting_anomaly'):
            raise ValueError(f"recorded export anomaly: {manifest['known_preexisting_anomaly']}")
        _validate_manifest(manifest, files)
        row.update(kind='logical_backup', verification='manifest_and_sizes', boundary=_manifest_boundary(manifest))
    except VERIFY_ERRORS as exc:
        row['detail'] = str(exc)
    return row, manifest, files


def inspect_backup(path, *, require_sha_verify=False):
    """Inspect one entry. Request a deep check to prove full restore completeness and checksums."""
    row, manifest, files = _inspect(Path(path).absolute())
    if require_sha_verify and row['kind'] == 'logical_backup':
        _verify(row, manifest, files)
    return row


def _graph_rows(path):
    """Decode the writer's group/nodes/relationships object incrementally, one row at a time."""
    decoder = json.JSONDecoder(parse_float=lambda _: None)  # Recovery invariants never inspect vector values.
    with path.open(encoding='utf-8', newline='') as stream:
        buffer, offset = '', 0

        def peek():
            nonlocal buffer, offset
            while True:
                while offset < len(buffer) and buffer[offset] in ' \r\n\t':
                    offset += 1
                if offset < len(buffer):
                    return buffer[offset]
                buffer, offset = stream.read(GRAPH_CHUNK), 0
                if not buffer:
                    return ''

        def take(token):
            nonlocal offset
            if peek() != token:
                raise ValueError(f'expected {token!r} in graph export')
            offset += 1

        def value():
            nonlocal buffer, offset
            peek()
            while True:
                try:
                    decoded, offset = decoder.raw_decode(buffer, offset)
                    return decoded
                except json.JSONDecodeError:
                    if len(buffer) - offset > GRAPH_ROW_LIMIT or not (more := stream.read(GRAPH_CHUNK)):
                        raise
                    buffer, offset = buffer[offset:] + more, 0

        take('{')
        seen = set()
        while True:
            field = value()
            if field not in ('group', 'nodes', 'relationships') or field in seen:
                raise ValueError('unexpected or duplicate graph export field')
            seen.add(field)
            take(':')
            if field == 'group':
                yield field, value()
            else:
                take('[')
                if peek() != ']':
                    while True:
                        if peek() != '{':
                            raise ValueError(f'invalid {field} row')
                        yield field, value()
                        if peek() == ']':
                            break
                        take(',')
                take(']')
            if peek() == '}':
                break
            take(',')
        take('}')
        if len(seen) != 3 or peek():
            raise ValueError('incomplete graph export or trailing content')


def _verify(row, manifest, files, *, full_sha=True, graph_cache=None):
    """Re-derive restore requirements while keeping only recovery metadata in memory."""
    try:
        root = bk.extended(Path(row['path']))
        graph_cache = {} if graph_cache is None else graph_cache
        graph_info = files['graph.json']
        graph_key = ((graph_info.st_dev, graph_info.st_ino or str(root), graph_info.st_size, graph_info.st_mtime_ns),
                     manifest['files']['graph.json']['sha256'], manifest['format'])
        for rel, meta in manifest['files'].items():
            if rel == 'graph.json' and graph_key in graph_cache:
                continue
            if full_sha or rel == 'graph.json' or rel.startswith(('registry/', 'projection/', 'relations/', 'feedback/')):
                with (root / rel).open('rb') as stream:
                    if hashlib.file_digest(stream, 'sha256').hexdigest() != meta['sha256']:
                        raise ValueError(f'checksum mismatch: {rel}')
        prefix = _schema(manifest['format'])
        if graph_key not in graph_cache:
            graph = dict(nodes=[], relationships=[])
            relevant = {f'{prefix}_{key}' for key in ('logical_id', 'contract', 'source_ref', 'record_id',
                                                       'revision', 'committed', 'evidence')} | {'episodes'}
            for field, item in _graph_rows(root / 'graph.json'):
                if field == 'group':
                    graph['group'] = item
                elif field == 'nodes':
                    graph[field].append({key: item[key] for key in ('uuid', 'labels')})
                else:
                    props = item['props']
                    graph[field].append(dict(type=item['type'], start=item['start'], end=item['end'],
                                            props={key: props[key] for key in relevant & props.keys()}
                                            if item['type'] == 'RELATES_TO' else {}))
            node_ids = {node['uuid'] for node in graph['nodes']}
            if (None in node_ids or len(node_ids) != len(graph['nodes']) or
                    any(edge['start'] not in node_ids or edge['end'] not in node_ids for edge in graph['relationships'])):
                raise ValueError('graph contains invalid node identities or missing endpoints')
            graph_cache[graph_key] = graph
        graph = graph_cache[graph_key]
        bk.require_complete(Path(row['path']), manifest, graph, schema_prefix=prefix)
        records, logicals = _graph_identity(graph, prefix)
        if len(records) != manifest['records'] or len(logicals) != manifest['logical_ids']:
            raise ValueError('graph disagrees with manifest record or logical ID totals')
        row['verification'] = 'restore_contract_and_sha256' if full_sha else 'restore_contract_and_boundary_sha256'
        return True
    except VERIFY_ERRORS as exc:
        row.update(kind='unresolved', verification=None, detail=str(exc))
        return False


def _graph_identity(graph, prefix):
    edges = [item['props'] for item in graph['relationships'] if item['type'] == 'RELATES_TO']
    return tuple({row[key] for row in edges if row.get(key)}
                 for key in (f'{prefix}_record_id', f'{prefix}_logical_id'))


def compute_state_boundary(group, *, graph_counts_and_fingerprint=None, registry=None,
                           projection_dir=None, relation_log_path=None):
    """Derive group companion digests from the same files included by the backup writer.

    Graph metadata must supply a source inventory (or the exported graph itself),
    database, counts, record totals and the exact serialized graph SHA-256.
    Missing graph metadata yields an incomplete boundary, which reuse refuses.
    """
    boundary = dict(graph_counts_and_fingerprint or {})
    graph = boundary.pop('graph', None)
    registry = Path(registry) if registry is not None else bk.effective_registry()
    projection = Path(projection_dir) if projection_dir is not None else bk.projection_path(group)
    log = Path(relation_log_path) if relation_log_path is not None else bk.relation_log()
    projection_files = {}
    refs = set(boundary.pop('sources', ()))
    if bk.extended(projection).exists():
        for path in bk.extended(projection).iterdir():
            if path.name == 'ingest.lock':
                continue
            info = path.lstat()
            if _redirected(info) or not stat.S_ISREG(info.st_mode):
                raise ValueError(f'unrecognized projection state: {path.name}')
            raw = path.read_bytes()
            projection_files[f'projection/{path.name}'] = bk.sha(raw)
            if path.name == 'projected.jsonl':
                refs.update(json.loads(line)['ref'] for line in raw.splitlines() if line.strip())
    if graph is not None:
        if graph['group'] != group:
            raise ValueError('graph export group differs from the requested group')
        records, logicals = _graph_identity(graph, bk.owner.SCHEMA_PREFIX)
        refs.update(row['props'][bk.owner.prop('source_ref')] for row in graph['relationships']
                    if row['type'] == 'RELATES_TO' and row['props'].get(bk.owner.prop('source_ref')))
        digest = hashlib.sha256()
        # Match backup.py's JSON byte representation, with no second graph-sized allocation.
        encoder = json.JSONEncoder(ensure_ascii=False)
        digest.update(b'{"group": ' + encoder.encode(group).encode('utf-8'))
        for field in ('nodes', 'relationships'):
            digest.update(f', "{field}": ['.encode('utf-8'))
            for i, row in enumerate(graph[field]):
                if i:
                    digest.update(b', ')
                digest.update(encoder.encode(row).encode('utf-8'))
            digest.update(b']')
        digest.update(b'}')
        boundary.update(counts=bk.counts(graph), records=len(records), logical_ids=len(logicals),
                        graph_fingerprint=digest.hexdigest())
        boundary['feedback_digest'] = _json_digest({f'feedback/{path.relative_to(bk.FEEDBACK).as_posix()}':
            bk.sha(bk.extended(path).read_bytes()) for path, _, _ in bk.group_feedback(refs, records, logicals, registry)})
    registry_files = {}
    for ref in refs:
        name = bk.digest(ref)[:16] + '.jsonl'
        ledger = bk.extended(registry / name)
        if ledger.is_file():
            registry_files[f'registry/{name}'] = bk.sha(ledger.read_bytes())
    relation_rows = bk.group_relation_rows(log, group)
    relation_files = {}
    for row in relation_rows:
        name, raw = bk.reviewed_relation(row)
        if raw is not None:
            relation_files[f'relations/{name}'] = bk.sha(raw)
    relation_boundary = {'relations/log.jsonl': bk.sha(bk.relation_log_bytes(relation_rows))} if relation_rows else {}
    if graph is not None or 'sources' in (graph_counts_and_fingerprint or {}):
        boundary['registry_digest'] = _json_digest(registry_files)
    boundary.update(group=group, projection_digest=_json_digest(projection_files),
                    relation_log_digest=_json_digest(relation_boundary), reviewed_relations_digest=_json_digest(relation_files))
    return boundary


def _entries(root):
    root = Path(root).resolve()
    if not root.exists():
        return []
    return sorted((root / entry.name for entry in bk.extended(root).iterdir() if entry.name != LOCK_NAME),
                  key=lambda entry: entry.name.casefold())


def _purpose(row):
    return (row['group'], row['neo4j']['database'], row['neo4j']['uri'], row['purpose'])


def _age_limit(max_age_hours):
    if max_age_hours is None:
        return None
    if not math.isfinite(max_age_hours) or max_age_hours < 0:
        raise ValueError('max_age_hours must be finite and nonnegative')
    return timedelta(hours=max_age_hours)


def find_reusable_backup(backups_root, group, *, live_boundary, max_age_hours=None, pinned_backup=None,
                         require_sha_verify=False):
    """Return the newest exact boundary match, or verify the exact recorded resume pin."""
    root = Path(backups_root).resolve()
    receipt = dict(reusable=False, candidate=None, reason='no_complete_backup', mismatch_fields=[], checked_count=0)
    age_limit = _age_limit(max_age_hours)
    now = datetime.now(timezone.utc)
    if pinned_backup is not None:
        if not isinstance(pinned_backup, dict):
            return dict(receipt, reason='pinned_manifest_digest_required')
        expected = pinned_backup.get('manifest_sha256')
        name = pinned_backup.get('dir') or pinned_backup.get('path') or pinned_backup.get('backup')
        if not isinstance(expected, str) or not SHA256.fullmatch(expected):
            return dict(receipt, reason='pinned_manifest_digest_required')
        if not isinstance(name, (str, os.PathLike)):
            return dict(receipt, reason='invalid_pinned_backup_path')
        path = Path(name)
        if not path.is_absolute() and path.parent != Path('.'):
            path = path.absolute()
        path = path if path.is_absolute() else root / path
        if path.parent.resolve() != root:
            return dict(receipt, reason='invalid_pinned_backup_path')
        row, manifest, files = _inspect(root / path.name)
        receipt['checked_count'] = 1
        if row.get('manifest_sha256') != expected:
            return dict(receipt, reason='pinned_manifest_mismatch', mismatch_fields=['manifest_sha256'])
        database = (live_boundary or {}).get('database') or pinned_backup.get('database')
        uri = (live_boundary or {}).get('uri') or pinned_backup.get('uri')
        if row.get('group') != group or (database and (row.get('neo4j') or {}).get('database') != database) or (
                uri and (row.get('neo4j') or {}).get('uri') != uri):
            return dict(receipt, reason='pinned_scope_mismatch')
        if row['kind'] != 'logical_backup' or not _verify(row, manifest, files):
            return dict(receipt, reason='pinned_backup_incomplete', detail=row['detail'])
        return dict(receipt, reusable=True, candidate=row['path'], reason='exact_pinned_resume')

    live = live_boundary or {}
    required = ('database', *BOUNDARY_FIELDS)
    missing = [key for key in required if live.get(key) is None or live[key] == '']
    if missing or live.get('group', group) != group:
        return dict(receipt, reason='live_boundary_incomplete', mismatch_fields=missing or ['group'])
    candidates = []
    for path in _entries(root):
        row, manifest, files = _inspect(path)
        receipt['checked_count'] += 1
        if row['kind'] == 'logical_backup' and row['group'] == group:
            candidates.append((row, manifest, files))
    closest = None
    for row, manifest, files in sorted(candidates, key=lambda item: _timestamp(item[0]['created_at']), reverse=True):
        boundary = dict(row['boundary'], database=row['neo4j']['database'], uri=row['neo4j']['uri'], purpose=row['purpose'])
        fields = [key for key in boundary if key in live]
        mismatch = [key for key in fields if boundary[key] != live[key]]
        if age_limit is not None and not timedelta(0) <= now - _timestamp(row['created_at']) <= age_limit:
            mismatch.append('created_at')
        if mismatch:
            if closest is None or len(mismatch) < len(closest['mismatch_fields']):
                closest = dict(reason='boundary_mismatch', mismatch_fields=mismatch)
            continue
        if _verify(row, manifest, files, full_sha=require_sha_verify):
            return dict(receipt, reusable=True, candidate=row['path'], reason='exact_boundary_match')
        closest = dict(reason='candidate_verification_failed', mismatch_fields=[], detail=row['detail'])
    return dict(receipt, **(closest or {}))


def _atomic_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode='w', encoding='utf-8', newline='\n', dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _milestone_name(name):
    if (not isinstance(name, str) or not name or name.casefold() == LOCK_NAME or name.endswith(('.', ' ')) or
            any(c in name for c in '\\/:\x00')):
        raise ValueError('expected a direct backup directory name')
    return name


def list_milestones(milestones=MILESTONES):
    path = Path(milestones)
    try:
        registry = json.loads(_read_metadata(path))
    except FileNotFoundError:
        return {}
    if not isinstance(registry, dict):
        raise ValueError('milestone registry must be an object keyed by backup name')
    for name, entry in registry.items():
        if _milestone_name(name) != entry['backup_name']:
            raise ValueError(f'milestone key and entry disagree: {name}')
        for field in ('milestone_name', 'reason', 'retention_decision', 'designated_at', 'designated_by'):
            if not isinstance(entry[field], str) or not entry[field].strip():
                raise ValueError(f'invalid {field} for milestone {name}')
        _timestamp(entry['designated_at'])
        _retention_decision(entry['retention_decision'])
    return registry


def _retention_decision(decision):
    if decision == 'retain_indefinitely':
        return
    if decision.startswith('review_after:'):
        date.fromisoformat(decision.partition(':')[2])
        return
    raise ValueError('retention decision must be retain_indefinitely or review_after:YYYY-MM-DD')


def _assert_outside_backup_root(path, backups_root):
    path = Path(path).resolve()
    if any(path.is_relative_to(Path(root).resolve()) for root in (backups_root, BACKUPS_ROOT)):
        raise ValueError('milestone and report paths must be outside the backup directory')


def mark_milestone(backup_name, milestone_name, reason, retention_decision='retain_indefinitely', *, designated_by,
                   milestones=MILESTONES, backups_root=BACKUPS_ROOT):
    root, path = Path(backups_root).resolve(), Path(milestones).resolve()
    name = _milestone_name(backup_name)
    _assert_outside_backup_root(path, root)
    _retention_decision(retention_decision)
    if not all(isinstance(value, str) and value.strip() for value in (milestone_name, reason, designated_by)):
        raise ValueError('milestone name, reason and designator are required')
    with locked(bk.retention_root_lock(root)), locked(path.with_suffix('.json.lock')):
        if not (root / name).is_dir() or _redirected((root / name).lstat()):
            raise ValueError(f'backup directory does not exist or is redirected: {name}')
        registry = list_milestones(path)
        entry = dict(backup_name=name, milestone_name=milestone_name, reason=reason,
                     retention_decision=retention_decision, designated_at=datetime.now(timezone.utc).isoformat(),
                     designated_by=designated_by)
        registry[name] = entry
        _atomic_json(path, registry)
        return entry


def unmark_milestone(backup_name, *, milestones=MILESTONES, backups_root=BACKUPS_ROOT):
    root, path = Path(backups_root).resolve(), Path(milestones).resolve()
    name = _milestone_name(backup_name)
    _assert_outside_backup_root(path, root)
    with locked(bk.retention_root_lock(root)), locked(path.with_suffix('.json.lock')):
        registry = list_milestones(path)
        entry = registry.pop(name, None)
        if entry is not None:
            _atomic_json(path, registry)
        return entry


def _pin_values(value, *, in_backup=False, field=''):
    if isinstance(value, dict):
        for key, child in value.items():
            key = key.lower().replace('-', '_')
            # A named backup object commonly carries dir/path/manifest plus its digest.
            nested = in_backup and key in ('dir', 'path', 'name', 'manifest', 'file', 'target')
            relevant = key in BACKUP_FIELDS or key.endswith(('_backup_path', '_backup_dir')) or nested
            yield from _pin_values(child, in_backup=relevant, field=key)
    elif isinstance(value, list):
        for child in value:
            yield from _pin_values(child, in_backup=in_backup, field=field)
    elif isinstance(value, str) and in_backup:
        yield field, value


def _pin_target(raw, root, names):
    if not raw or '\0' in raw or '\n' in raw:
        return None
    path = Path(raw.replace('\\', '/').removeprefix('//?/'))
    if '..' in path.parts:
        return None
    if not path.is_absolute() and len(path.parts) == 1:
        return names.get(path.name.casefold())
    if not path.is_absolute():
        # Receipts may be repository-relative or relative to the backup root itself.
        if path.parts[:2] == ('data', 'backups') and root == BACKUPS_ROOT.resolve():
            path = root.joinpath(*path.parts[2:])
        else:
            path = bk.ROOT / path
    try:
        relative = path.relative_to(root)
    except ValueError:
        return None
    return names.get(relative.parts[0].casefold()) if relative.parts else None


def _pin_source(path):
    original = bk.ordinary(path)
    return (original.relative_to(bk.ROOT).as_posix() if original.is_relative_to(bk.ROOT)
            else str(original))


def _pin_paths(base, root, milestones, issues):
    if not base.exists():
        return
    pending = [bk.extended(base)]
    while pending:
        parent = pending.pop()
        try:
            with os.scandir(parent) as entries:
                for entry in sorted(entries, key=lambda item: item.name, reverse=True):
                    name = entry.name
                    stem, ext = os.path.splitext(name.lower())
                    operational = (ext == '.json' and OPERATIONAL_JSON.search(stem) or
                                   ext == '.jsonl' and re.search(r'rollback|pins?|recover|^relations$', stem, re.I))
                    if entry.is_dir(follow_symlinks=False):
                        child = Path(entry.path)
                        if name.startswith('backup-retention-report-') or bk.ordinary(child) == root:
                            continue
                        if not _redirected(entry.stat(follow_symlinks=False)):
                            pending.append(child)
                            continue
                    elif operational:
                        path = Path(entry.path)
                        if bk.ordinary(path) != milestones:
                            yield path
                        continue
                    elif not entry.is_symlink():
                        continue
                    issues.append(dict(source=_pin_source(Path(entry.path)), detail='redirected recovery metadata entry'))
        except OSError as exc:
            issues.append(dict(source=_pin_source(parent), detail=str(exc)))


def _large_metadata_mentions(path, known):
    """Conservatively pin any named backup mentioned in an oversized recovery document.

    Recognize literal and JSON-escaped ASCII names. Keep the decision unresolved if
    the file exceeds the streaming limit or a current name cannot use this scan.
    """
    if not all(re.fullmatch(r'[a-z0-9_.-]+', name) for name in known):
        raise ValueError('large recovery metadata cannot establish pins for non-ASCII backup names')
    needles = {name.encode('ascii'): target for name, target in known.items()}
    overlap = 6 * max(map(len, needles), default=0) + 6
    matches, tail, read = set(), b'', 0
    with path.open('rb') as stream:
        original = os.fstat(stream.fileno())
        if original.st_size > LARGE_METADATA_LIMIT:
            raise ValueError('operational metadata exceeds the 512 MiB streaming limit')
        while block := stream.read(PIN_SCAN_CHUNK):
            read += len(block)
            if read > LARGE_METADATA_LIMIT:
                raise ValueError('operational metadata exceeds the 512 MiB streaming limit')
            combined = tail + block
            decoded = ASCII_JSON_ESCAPE.sub(lambda item: bytes.fromhex(item[1].decode('ascii')), combined).lower()
            matches.update(target for needle, target in needles.items() if needle in decoded)
            tail = combined[-overlap:]
        final = os.fstat(stream.fileno())
        if read != original.st_size or final.st_size != original.st_size or final.st_mtime_ns != original.st_mtime_ns:
            raise ValueError('operational metadata changed during read')
    return sorted(matches)


def _read_pins(root, names, runs_root, state_root, milestones):
    pins, issues = defaultdict(list), []
    scanned_large = []
    known = {name.casefold(): name for name in names}

    def pin(target, reason, source):
        if target:
            entry = dict(reason=reason, source=source)
            if entry not in pins[target]:
                pins[target].append(entry)

    checked = 0
    for base in (runs_root, state_root):
        for path in _pin_paths(base, root, milestones, issues):
            checked += 1
            source = _pin_source(path)
            if checked > SCAN_FILE_LIMIT:
                issues.append(dict(source=source, detail='recovery metadata scan exceeds 50,000 documents'))
                break
            try:
                info = path.lstat()
                if _redirected(info) or not stat.S_ISREG(info.st_mode):
                    raise ValueError('non-regular or redirected recovery metadata file')
                if info.st_size > METADATA_LIMIT:
                    is_rollback = re.search(r'rollback|applied|receipt', source, re.I)
                    for target in _large_metadata_mentions(path, known):
                        pin(target, 'rollback_receipt_pin' if is_rollback else 'active_run_pin', source)
                    scanned_large.append(source)
                    continue
                raw = _read_metadata(path)
                # Large collections of source/run metadata rarely carry a backup reference.
                # Always parse recovery receipts and pointers, including malformed ones.
                strong = re.search(r'receipt|rollback|pin|latest|(?:^|[-_])recovery', path.stem, re.I)
                recovery_dir = any(re.match(r'reconcil|.*fold|.*rollback', part, re.I)
                                   for part in bk.ordinary(path).relative_to(base).parts[:-1])
                if not (strong or recovery_dir or b'backup' in raw.lower()):
                    continue
                documents = ([json.loads(line) for line in raw.splitlines() if line.strip()]
                             if path.suffix == '.jsonl' else [json.loads(raw)])
                if (path.name == 'backup-retention.json' and bk.ordinary(path).is_relative_to(state_root)
                        and isinstance(documents[0], dict) and isinstance(documents[0].get('protected_pins'), list)):
                    # Adopt the existing operational recovery pins. Its historical milestone guesses and
                    # report-only candidates do not designate milestones or authorize expiry.
                    reasons = dict(protected_recovery_set='physical_recovery_set',
                                   protected_rollback_pin='rollback_receipt_pin', protected_active_pin='active_run_pin')
                    for item in documents[0].get('protected_pins', []):
                        target = _pin_target(item['path'], root, known)
                        pin(target, reasons[item['kind']], source)
                    continue
                for doc in documents:
                    is_physical = isinstance(doc, dict) and any(key in doc for key in ('neo4j_dump', 'physical_store', 'physical_backup'))
                    is_rollback = re.search(r'rollback|applied|receipt', source, re.I)
                    for field, ref in _pin_values(doc):
                        reason = ('physical_recovery_set' if is_physical else 'rollback_receipt_pin'
                                  if is_rollback or 'rollback' in field else 'active_run_pin')
                        pin(_pin_target(ref, root, known), reason, source)
            except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:
                issues.append(dict(source=source, detail=str(exc)))
        if checked > SCAN_FILE_LIMIT:
            break

    if root == BACKUPS_ROOT.resolve():
        for launcher in sorted(bk.ROOT.glob('Run-*.ps1')):
            try:
                text = _read_metadata(launcher).decode('utf-8-sig')
                for ref in re.findall(r'''['"](data[/\\]backups[/\\][^'"\r\n]+)['"]''', text, re.I):
                    pin(_pin_target(ref, root, known), 'scheduled_default_pin', _pin_source(launcher))
            except (OSError, ValueError) as exc:
                issues.append(dict(source=_pin_source(launcher), detail=str(exc)))
        configured_backup = bk.owner.env('RECONCILE_BACKUP')
        if configured_backup:
            pin(_pin_target(configured_backup, root, known), 'scheduled_default_pin', 'env:RECONCILE_BACKUP')
    try:
        for name in list_milestones(milestones):
            pin(known.get(name.casefold()), 'milestone', _pin_source(milestones))
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        issues.append(dict(source=_pin_source(milestones), detail=str(exc)))
    return pins, dict(checked_count=checked, issues=issues, large_files_checked=scanned_large)


def plan_retention(backups_root=BACKUPS_ROOT, *, runs_root=None, state_root=None, milestones=None):
    """Plan expiry with a strictly newer, fully verified replacement on the same recovery scope."""
    root = Path(backups_root).resolve()
    runs = Path(runs_root or root.parent / 'runs').resolve()
    state = Path(state_root or root.parent / 'state').resolve()
    milestones = Path(milestones or state / MILESTONES.name).resolve()
    inspected = {path.name: _inspect(path) for path in _entries(root)}
    pins, scan = _read_pins(root, inspected, runs, state, milestones)
    groups = defaultdict(list)
    graph_cache = {}
    for name, (row, manifest, files) in inspected.items():
        row.update(pins=pins[name], reasons=sorted({pin['reason'] for pin in pins[name]}),
                   superseded_by=None, reclaimable_bytes=0)
        if row['kind'] == 'physical_recovery_set':
            row['status'] = 'protected'
            if 'physical_recovery_set' not in row['reasons']:
                row['reasons'].append('physical_recovery_set')
        elif row['kind'] == 'logical_backup':
            groups[_purpose(row)].append((row, manifest, files))
        else:
            row['status'] = 'unresolved'
    for members in groups.values():
        replacement = None
        for row, manifest, files in sorted(members, key=lambda item: _timestamp(item[0]['created_at']), reverse=True):
            created = _timestamp(row['created_at'])
            if replacement is None or created == _timestamp(replacement['created_at']):
                if _verify(row, manifest, files, graph_cache=graph_cache):
                    replacement = replacement or row
                    row['status'] = 'protected'
                    row['reasons'].append('latest_valid_for_group')
                else:
                    row['status'] = 'unresolved'
            elif row['pins']:
                row['status'] = 'protected'
            elif scan['issues']:
                row.update(status='unresolved', detail='recovery pin scan could not be completed')
            elif _verify(row, manifest, files, graph_cache=graph_cache):
                row.update(status='eligible_for_expiry', superseded_by=replacement['name'],
                           reclaimable_bytes=row['unshared_bytes'])
            else:
                row['status'] = 'unresolved'
            # Keep memory bounded to one parsed graph, even with many different backups.
            if len(graph_cache) > 1:
                graph_cache.pop(next(iter(graph_cache)))
    rows = [row for row, _, _ in inspected.values()]
    totals = {key + '_bytes': sum(row['total_bytes'] or 0 for row in rows if row['status'] == key)
              for key in ('protected', 'unresolved', 'eligible_for_expiry')}
    totals.update(total_bytes=sum(row['total_bytes'] or 0 for row in rows),
                  reclaimable_bytes=sum(row['reclaimable_bytes'] for row in rows),
                  file_count=sum(row['file_count'] or 0 for row in rows), backup_count=len(rows),
                  entries_without_exact_size=sum(row['total_bytes'] is None for row in rows),
                  milestone_count=sum('milestone' in row['reasons'] for row in rows))
    return dict(mode='report_only', created_at=datetime.now(timezone.utc).isoformat(), backups_root=str(root),
                backups=rows, totals=totals, pin_scan=scan,
                deleted=[], deleted_count=0, bytes_freed=0)


def expire_backups(backups_root=BACKUPS_ROOT, *, apply=False, confirm_names=None, runs_root=None, state_root=None,
                   milestones=None, report_dir=None):
    """Run the plan read-only, or recheck and remove eligible directories under the writer lock."""
    root = Path(backups_root).resolve()
    runs = Path(runs_root or root.parent / 'runs').resolve()
    state = Path(state_root or root.parent / 'state').resolve()
    registry = Path(milestones or state / MILESTONES.name).resolve()
    options = dict(runs_root=runs, state_root=state, milestones=registry)
    if not apply:
        receipt = plan_retention(root, **options)
        if report_dir is not None:
            write_report(report_dir, receipt)
        return receipt
    report_dir = Path(report_dir or default_report_dir(runs)).resolve()
    _assert_outside_backup_root(report_dir, root)
    names = None if confirm_names is None else set(map(_milestone_name, confirm_names))
    with locked(bk.retention_root_lock(root)):
        receipt = plan_retention(root, **options)
        receipt.update(mode='apply', refused=[], pending=None)
        candidates = {row['name']: row for row in receipt['backups'] if row['status'] == 'eligible_for_expiry'}
        requested = sorted(candidates if names is None else names)
        receipt['refused'] = [dict(name=name, reason='not_eligible_for_expiry') for name in requested if name not in candidates]
        write_report(report_dir, receipt)
        for name in requested:
            if name not in candidates:
                continue
            row = candidates[name]
            replacement_name = row['superseded_by']
            target = root / name
            replacement, manifest, files = _inspect(root / replacement_name)
            if (replacement['kind'] != 'logical_backup' or _purpose(replacement) != _purpose(row) or
                    _timestamp(replacement['created_at']) <= _timestamp(row['created_at']) or
                    not _verify(replacement, manifest, files)):
                receipt['refused'].append(dict(name=name, reason='eligibility_changed'))
                write_report(report_dir, receipt)
                continue
            pins, scan = _read_pins(root, (name, replacement_name), runs, state, registry)
            current, _, current_files = _inspect(target)
            current_replacement, _, replacement_files = _inspect(root / replacement_name)
            if (scan['issues'] or pins[name] or current['kind'] != 'logical_backup' or
                    current.get('manifest_sha256') != row['manifest_sha256'] or
                    current_replacement.get('manifest_sha256') != replacement['manifest_sha256'] or
                    current_replacement['kind'] != 'logical_backup' or
                    any((info.st_ino, info.st_size, info.st_mtime_ns) !=
                        (replacement_files[rel].st_ino, replacement_files[rel].st_size, replacement_files[rel].st_mtime_ns)
                        for rel, info in files.items() if rel in manifest['files'])):
                receipt['refused'].append(dict(name=name, reason='eligibility_changed'))
                write_report(report_dir, receipt)
                continue
            if target.resolve().parent != root or target.resolve() != target:
                receipt['refused'].append(dict(name=name, reason='backup_path_changed'))
                write_report(report_dir, receipt)
                continue
            removed = dict(name=name, path=str(target), superseded_by=replacement_name,
                           replacement_manifest_sha256=replacement['manifest_sha256'],
                           logical_bytes_removed=current['total_bytes'], bytes_freed=_reclaimable(current_files))
            receipt['pending'] = removed
            write_report(report_dir, receipt)
            try:
                shutil.rmtree(bk.extended(target))
            except OSError as exc:
                receipt['pending'] = dict(removed, error=str(exc))
                write_report(report_dir, receipt)
                raise
            receipt['pending'] = None
            receipt['deleted'].append(removed)
            receipt['deleted_count'] += 1
            receipt['bytes_freed'] += removed['bytes_freed']
            write_report(report_dir, receipt)
    return receipt


def default_report_dir(runs_root=RUNS_ROOT):
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    return Path(runs_root) / f'backup-retention-report-{stamp}'


def write_report(report_dir, receipt):
    report_dir = Path(report_dir).resolve()
    _assert_outside_backup_root(report_dir, receipt['backups_root'])
    report_dir.mkdir(parents=True, exist_ok=True)
    _atomic_json(report_dir / 'receipt.json', receipt)
    totals = receipt['totals']
    proposal = ('## Proposal\n\nKeep nightly retention in report-only mode while reviewing the cited recovery pins.'
                if receipt['mode'] == 'report_only' else
                '## Applied expiry\n\nThe receipt lists completed removals, refusals and any interrupted removal.')
    lines = ['# Which backup copies can nightly maintenance retire?', '', proposal, '',
             '- **Big benefit.** A copy becomes eligible only after its recovery scope has a newer backup with verified payloads.',
             '- **Big risk.** Losing an exact rollback input can strand an active run. Run receipts, physical recovery sets and explicit milestones protect those paths.',
             '- **Little cost.** Verifying a prospective replacement reads its payloads. Existing hardlinks can reduce the bytes reclaimed.', '',
             f"Measured **{totals['total_bytes']:,} bytes** across **{totals['backup_count']}** entries. "
             f"Protected **{totals['protected_bytes']:,} bytes**, held as unresolved **{totals['unresolved_bytes']:,} bytes**, "
             f"and estimated **{totals['reclaimable_bytes']:,} reclaimable bytes**. "
             f"Deleted **{receipt['deleted_count']}** backup directories.", '',
             '| Backup | Status | Bytes | Files | Reason or replacement | Pin evidence |',
             '|---|---|---:|---:|---|---|']

    def cell(value):
        return str(value).replace('|', '\\|').replace('\n', ' ')

    for row in receipt['backups']:
        reasons = row['reasons'] + ([f"superseded by {row['superseded_by']}"] if row['superseded_by'] else [])
        if row['detail']:
            reasons.append(row['detail'])
        first_by_reason = {}
        for pin in row['pins']:
            first_by_reason.setdefault(pin['reason'], pin['source'])
        citations = [f"`{source}`" for source in first_by_reason.values()]
        if len(row['pins']) > len(first_by_reason):
            citations.append(f"{len(row['pins']) - len(first_by_reason)} more in [receipt](receipt.json)")
        size = f"{row['total_bytes']:,}" if row['total_bytes'] is not None else 'unknown'
        lines.append('| ' + ' | '.join(map(cell, (row['name'], row['status'], size, row['file_count'],
                                                ', '.join(reasons), ', '.join(citations) or '—'))) + ' |')
    lines.extend(['', '## Evidence', '',
                  f"The pin scan examined {receipt['pin_scan']['checked_count']:,} operational metadata files and recorded "
                  f"{len(receipt['pin_scan']['issues'])} issue(s). Each inventory row includes its inspection depth in the [structured receipt](receipt.json).",
                  f"Scanned {len(receipt['pin_scan']['large_files_checked'])} large documents in chunks for any mention of an inventoried backup name.",
                  'Byte totals sum file lengths, including each hardlink path. Reclaimable bytes count file lengths whose last link would be removed. Filesystem allocation can differ.',
                  f"The explicit registry designates {totals['milestone_count']} of the inventoried backups.",
                  'Recovery scope includes the group, Neo4j URI and database, and the backup purpose. Projections, source registry ledgers and relation journals participate in reuse.',
                  ''])
    (report_dir / 'REPORT.md').write_text('\n'.join(lines), encoding='utf-8')
    return report_dir
