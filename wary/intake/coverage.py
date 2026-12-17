"""Read-only reconciliation of saved native chats with local and canonical evidence.

No capture, admission, extraction, embedding, graph mutation or network discovery.
An offline receipt is deliberately weaker than a fresh read of the graph.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import socket

from wary.intake import owner, personal_sources as personal, recurring_sources as sources
from wary.extract import prepare

SCHEMA = 'wary-device-coverage-v1'


def _sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _read(path: Path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def _projection(group: str | None, target_id: str, issues: list) -> dict:
    if not group:
        return {}
    from wary.graph.records import group_directory
    path = group_directory(owner.ROOT / 'data/state/record-projection', group) / 'projected.jsonl'
    latest = {}
    if not path.exists():
        return latest
    from wary.graph import projection_target
    try:
        if not projection_target.matches(path.parent, target_id):
            issues.append(dict(category='projection_ledger_target_unbound'))
    except (OSError, ValueError):
        issues.append(dict(category='projection_ledger_target_mismatch'))
    try:
        for number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                if not isinstance(row, dict) or not isinstance(row.get('ref'), str):
                    raise ValueError('invalid projection row')
                if row.get('status') in ('planned', 'committed'):
                    latest[row['ref']] = row
            except (ValueError, TypeError):
                issues.append(dict(category='projection_ledger_invalid', line=number))
    except OSError:
        issues.append(dict(category='projection_ledger_unreadable'))
    return latest


def _capture(entry, row):
    if entry is None:
        return 'not_admitted'
    if entry.get('withdrawn_at'):
        return 'withdrawn'
    if entry.get('sha256') != row['source_sha256']:
        return 'changed_since_capture'
    try:
        if _sha(Path(entry['path']).read_bytes()) != entry['sha256']:
            return 'snapshot_mismatch'
    except OSError:
        return 'snapshot_unavailable'
    return 'current'


def _ingestion(projected, row):
    if not projected:
        return 'not_recorded'
    if (projected.get('source_sha256') != row['source_sha256']
            or projected.get('dialogue_sha256') != row['dialogue_sha256']):
        return 'older_or_different_revision'
    if projected.get('status') == 'planned':
        return 'in_progress'
    if not isinstance(projected.get('revision'), str) or not re.fullmatch('[0-9a-f]{64}', projected['revision']):
        return 'unverifiable_receipt'
    return 'recorded'


def _graph_check(session, group, row, messages, projected):
    """Check every native episode part plus this revision's committed record IDs."""
    from neo4j import Query
    from wary.graph import records, projector
    from wary.recall.node_reads import published_episode
    parts = projector.episode_parts(messages, 0)
    prefix = owner.EP_PREFIX + records.digest(row['ref']) + ':'
    query = ('MATCH (ep:Episodic {group_id:$group}) WHERE ep.name STARTS WITH $prefix AND '
             + published_episode('ep') + owner.schema_text(
                 ' RETURN ep.name AS name, ep.content AS body, ep.wary_message_ids AS ids, '
                 'ep.wary_actor_role AS role, ep.wary_actor AS speaker, ep.valid_at AS at, '
                 'ep.wary_native_metadata AS native'))
    actual = {r['name']: r for r in session.run(Query(query, timeout=15), group=group, prefix=prefix)}
    missing = 0
    for part in parts:
        name = prefix + str(part['position']) + ':' + records.digest(part['body'])
        found = actual.get(name)
        if found is None:
            missing += 1
            continue
        at = found['at']
        if hasattr(at, 'to_native'):
            at = at.to_native()
        native = json.loads(found['native']) if found['native'] else {}
        if (found['body'] != part['body'] or found['ids'] != [records.digest(str(i)) for i in part['messages']]
                or found['role'] != part['role'] or found['speaker'] != part['speaker'] or at != part['at']
                or any(native.get(k) != v for k, v in part['native_metadata'].items())):
            missing += 1
    if missing:
        return dict(status='mismatch', missing_or_changed_parts=missing, expected_parts=len(parts))
    assignment = ((projected.get('identity_completion') or {}).get('assignment') or {}).get('records')
    if not isinstance(assignment, list) or any(not isinstance(a, dict) or not a.get('key') for a in assignment):
        return dict(status='episodes_verified_records_unknown', expected_parts=len(parts))
    revision = projected['revision']
    expected = {f"{records.digest(row['ref'])[:16]}:{revision[:12]}:{a['key']}" for a in assignment}
    query = owner.schema_text(
        'MATCH ()-[r:RELATES_TO {group_id:$group,wary_revision:$revision,wary_source_ref:$ref}]->() '
        'WHERE r.wary_record_id IS NOT NULL RETURN r.wary_record_id AS id, r.wary_committed AS committed')
    got = list(session.run(Query(query, timeout=15), group=group, revision=revision, ref=row['ref']))
    if len(got) != len(expected) or {r['id'] for r in got} != expected or any(r['committed'] is not True for r in got):
        return dict(status='mismatch', expected_record_ids=len(expected), actual_record_ids=len(got))
    return dict(status='verified', native_parts=len(parts), record_ids=len(expected), revision=revision)


def _canonical(path, issues):
    if path is None:
        return None
    try:
        report = _read(Path(path))
        if report.get('schema') != SCHEMA or not isinstance(report.get('sources'), list):
            raise ValueError('unsupported canonical report')
        timestamp = datetime.fromisoformat(report['observed_at'])
        if timestamp.tzinfo is None or timestamp > datetime.now(timezone.utc):
            raise ValueError('invalid observation time')
        refs = [r['ref'] for r in report['sources']]
        if any(not isinstance(ref, str) for ref in refs):
            raise ValueError('invalid canonical source')
        for row in report['sources']:
            if not isinstance(row.get('local_graph'), dict):
                raise ValueError('invalid canonical graph evidence')
            for name in ('source_sha256', 'dialogue_sha256'):
                if not isinstance(row.get(name), str) or not re.fullmatch('[0-9a-f]{64}', row[name]):
                    raise ValueError('invalid canonical source digest')
        if len(refs) != len(set(refs)):
            raise ValueError('ambiguous canonical report')
        return report
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        issues.append(dict(category='canonical_report_invalid'))
        return None


def audit(*, scopes=None, device=None, group=None, verify_graph=False, canonical_report=None):
    """Read configured/explicit scopes without approving them or modifying state."""
    issues, exclusions, rows = [], [], []
    config = {}
    config_path = owner.ROOT / 'data/state/recurring.json'
    if config_path.exists():
        try:
            config = _read(config_path)
            if not isinstance(config, dict):
                raise ValueError('invalid configuration')
        except (OSError, ValueError):
            issues.append(dict(category='configuration_unreadable'))
            config = {}
    scopes = scopes if scopes is not None else config.get('sources', [])
    group = group or config.get('group')
    if not scopes:
        issues.append(dict(category='no_source_scopes', next='Configure session folders or supply --source KIND=ABSOLUTE_FOLDER'))
    try:
        admissions = {e['ref']: e for e in personal._entries(personal.MANIFEST, owner.owner_name())}
    except (OSError, ValueError, TypeError, KeyError):
        admissions = {}
        issues.append(dict(category='admission_manifest_invalid'))
    settings = owner.neo4j_settings()
    settings = dict(settings, uri=config.get('neo4j_uri') or settings['uri'],
                    database=config.get('neo4j_database') or settings['database'])
    target_id = owner.neo4j_target_id(settings)
    contract_id = _sha(json.dumps(dict(owner=owner.owner_name(), role=owner.owner_role(),
                                     schema_prefix=owner.schema_prefix()), sort_keys=True).encode('utf-8'))
    projected = _projection(group, target_id, issues)
    canonical = _canonical(canonical_report, issues)
    seen = set()
    scope_reports = []
    for number, scope in enumerate(scopes, 1):
        if not isinstance(scope, dict):
            issues.append(dict(scope=number, category='invalid_source_scope'))
            continue
        label = dict(scope=number, kind=scope.get('kind'), status='observed', files=0)
        scope_reports.append(label)
        try:
            kind = personal.KIND_BY_CLI[scope['kind']]
            root = Path(scope['path']).expanduser()
            if not root.is_absolute() or not root.is_dir():
                raise ValueError('missing source root')
            root = root.resolve()
            candidates = sorted(set(sources._candidates(root, scope['kind'])))
            label['files'] = len(candidates)
        except (OSError, ValueError, KeyError, TypeError):
            label['status'] = 'unavailable'
            issues.append(dict(scope=number, category='source_root_unavailable'))
            continue
        for path in candidates:
            if (kind, path.resolve()) in seen:
                continue
            seen.add((kind, path.resolve()))
            locator = _sha(str(path.relative_to(root)).encode())[:16]
            try:
                if not path.resolve().is_relative_to(root):
                    raise ValueError('source outside scope')
                before = path.stat()
                content, raw = sources._raw_bytes(path)
                after = path.stat()
                if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
                    raise ValueError('source changing during read')
                if kind == 'Chat export' and (not isinstance(_read(path), dict) or 'conversation' not in _read(path)):
                    exclusions.append(dict(scope=number, source=locator, reason='not_a_conversation_export'))
                    continue
                for conversation_id in sources._export_ids(raw, kind):
                    ref = sources._native_ref(kind, path, raw, root, conversation_id)
                    entry = dict(ref=ref, kind=kind, conversation_id=conversation_id)
                    excluded = sources._excluded_source(raw, kind, entry, path)
                    if excluded:
                        exclusions.append(dict(scope=number, source=locator, ref=ref, reason=excluded))
                        continue
                    session_id = personal._session(raw, entry, path)
                    messages = personal._dialogue(raw, kind=kind, session=session_id)
                    if not any(m['role'] == 'user' for m in messages):
                        exclusions.append(dict(scope=number, source=locator, ref=ref, reason='no_native_human_dialogue'))
                        continue
                    row = dict(ref=ref, scope=number, source=locator, kind=scope['kind'], native_session_id=session_id,
                               observed_at=datetime.now(timezone.utc).isoformat(),
                               source_sha256=_sha(content), dialogue_sha256=prepare.dialogue_sha256(messages),
                               messages=len(messages), latest_message_at=sources._latest(raw, kind, messages).isoformat(),
                               capture=_capture(admissions.get(ref), dict(source_sha256=_sha(content))),
                               local_graph=dict(status='not_checked'), canonical_merge=dict(status='not_checked'))
                    row['ingestion'] = _ingestion(projected.get(ref), row) if group else 'group_not_selected'
                    if any(i['category'].startswith('projection_ledger_') for i in issues):
                        row['ingestion'] = 'unverifiable_ledger'
                    current = projected.get(ref) or {}
                    if row['ingestion'] == 'recorded':
                        row.update(accepted_revision=current['revision'], ingestion_recorded_at=current.get('at'))
                    if verify_graph:
                        row['_native_path'] = path
                    rows.append(row)
            except (OSError, ValueError, TypeError, KeyError, IndexError, RuntimeError):
                issues.append(dict(scope=number, source=locator, category='source_unreadable_or_changing'))
    # Duplicate native identities are explicit; never silently pick a convenient copy.
    duplicates = {r for r, count in Counter(row['ref'] for row in rows).items() if count > 1}
    if duplicates:
        issues.append(dict(category='duplicate_native_references', refs=sorted(duplicates)))
    graph = None
    if verify_graph and group:
        try:
            from neo4j import GraphDatabase, READ_ACCESS
            graph = GraphDatabase.driver(settings['uri'], auth=(settings['user'], settings['password']), connection_timeout=5)
            with graph.session(database=settings['database'], default_access_mode=READ_ACCESS) as session:
                for row in rows:
                    if row['ingestion'] == 'recorded' and row['ref'] not in duplicates:
                        content, raw = sources._raw_bytes(row['_native_path'])
                        if _sha(content) != row['source_sha256']:
                            row['local_graph'] = dict(status='source_changed_during_audit')
                            continue
                        messages = personal._dialogue(raw, kind=personal.KIND_BY_CLI[row['kind']], session=row['native_session_id'])
                        row['local_graph'] = _graph_check(session, group, row, messages, projected[row['ref']])
                        row['local_graph']['target_id'] = target_id
                        row['local_graph']['checked_at'] = datetime.now(timezone.utc).isoformat()
        except Exception as error:
            # Do not print driver messages: they can contain server addresses or credentials.
            issues.append(dict(category='graph_verification_failed', error_type=type(error).__name__))
        finally:
            if graph is not None:
                graph.close()
    elif verify_graph:
        issues.append(dict(category='graph_group_required'))
    peer_rows = {r['ref']: r for r in canonical['sources']} if canonical else {}
    for row in rows:
        row.pop('_native_path', None)
        if row['ref'] in duplicates:
            row['capture'] = 'ambiguous_native_identity'
            row['local_graph'] = dict(status='not_checked')
        if canonical:
            peer = peer_rows.get(row['ref'])
            matches = bool(peer and canonical.get('group') == group and canonical.get('contract_id') == contract_id
                           and peer.get('dialogue_sha256') == row['dialogue_sha256']
                           and peer.get('source_sha256') == row['source_sha256'])
            peer_graph = (peer or {}).get('local_graph') or {}
            revision = (peer or {}).get('accepted_revision')
            matches = matches and isinstance(revision, str) and bool(re.fullmatch('[0-9a-f]{64}', revision))
            matches = matches and (not row.get('accepted_revision') or row['accepted_revision'] == revision)
            if (matches and peer_graph.get('status') == 'verified' and peer_graph.get('revision') == revision
                    and canonical.get('target_id') and peer_graph.get('target_id') == canonical['target_id']
                    and peer.get('capture') == 'current' and peer.get('ingestion') == 'recorded' and row['ref'] not in duplicates):
                row['canonical_merge'] = dict(status='verified_at_report_time', revision=peer.get('accepted_revision'))
            else:
                row['canonical_merge'] = dict(status='not_verified_for_current_revision')
        row['next'] = ('Resolve source capture/admission' if row['capture'] != 'current' else
                       'Select the projection group with --group' if row['ingestion'] == 'group_not_selected' else
                       'Run or resume approved ingestion' if row['ingestion'] != 'recorded' else
                       'Resolve graph coverage mismatch before relying on this graph' if row['local_graph']['status'] not in ('not_checked', 'verified') else
                       'Transfer/import the exact accepted revision and audit the canonical device again' if row['canonical_merge']['status'] == 'not_verified_for_current_revision' else
                       'Check canonical merge evidence' if row['canonical_merge']['status'] == 'not_checked' else
                       'Compare current canonical reader before relying on fallback freshness')
    attention = bool(issues) or any(r['capture'] != 'current' or r['ingestion'] != 'recorded'
        or (verify_graph and r['local_graph']['status'] != 'verified')
        or (canonical_report and r['canonical_merge']['status'] != 'verified_at_report_time') for r in rows)
    result = dict(schema=SCHEMA, device=device or socket.gethostname(), observed_at=datetime.now(timezone.utc).isoformat(),
                  group=group, target_id=target_id, contract_id=contract_id, status='attention_required' if attention else 'observed',
                  scopes=scope_reports, sources=rows, exclusions=exclusions, issues=issues,
                  counts=dict(sources=len(rows), messages=sum(r['messages'] for r in rows), excluded=len(exclusions),
                              capture=dict(Counter(r['capture'] for r in rows)), ingestion=dict(Counter(r['ingestion'] for r in rows))),
                  limits=['Saved transcripts only; unsaved/missing native client sessions are not proven complete',
                          'Point-in-time per-device report, not a live fleet or reader/hook check',
                          'Offline ingestion receipts do not prove current graph contents; use --verify-graph',
                          'Canonical reports are supplied evidence, not authenticated network acknowledgements'])
    result['latest_native_message_at'] = max((r['latest_message_at'] for r in rows), key=datetime.fromisoformat, default=None)
    result['oldest_unsettled_source_updated_at'] = min((r['latest_message_at'] for r in rows
        if r['capture'] != 'current' or r['ingestion'] != 'recorded'), key=datetime.fromisoformat, default=None)
    if canonical:
        observed = datetime.fromisoformat(canonical['observed_at'])
        result['canonical_observation'] = dict(device=canonical.get('device'), target_id=canonical.get('target_id'), observed_at=canonical['observed_at'],
            age_seconds=max(0, (datetime.now(timezone.utc)-observed).total_seconds()), report_sha256=_sha(Path(canonical_report).read_bytes()))
    return result


def render(report):
    status_note = (
        ' (exit 2: unsettled or active chats found; not an audit error)'
        if report['status'] == 'attention_required' else ''
    )
    lines = [f"Device chat audit: {report['device']} - {report['observed_at']}",
             f"Status: {report['status']}{status_note}",
             f"{report['counts']['sources']} conversations; {report['counts']['messages']} messages; "
             f"{len(report['issues'])} issues; {len(report['exclusions'])} explicit exclusions",
             'Source | Messages | Latest native message | Capture | Ingestion | Local graph | Canonical merge']
    for row in report['sources']:
        lines.append(' | '.join((row['ref'], str(row['messages']), row['latest_message_at'], row['capture'], row['ingestion'], row['local_graph']['status'], row['canonical_merge']['status'])))
        if (row['capture'] != 'current' or row['ingestion'] != 'recorded'
                or row['local_graph']['status'] not in ('not_checked', 'verified')
                or row['canonical_merge']['status'] == 'not_verified_for_current_revision'):
            lines.append('Next: ' + row['next'])
    lines.extend('Issue: ' + json.dumps(issue, sort_keys=True) for issue in report['issues'])
    if any(issue.get('category') == 'source_unreadable_or_changing' for issue in report['issues']):
        lines.append('Note: source_unreadable_or_changing is expected for an active chat currently being written; rerun after closing it if it persists.')
    lines.extend('Limit: ' + limit for limit in report['limits'])
    if report.get('canonical_observation'):
        lines.append('Canonical observation: ' + json.dumps(report['canonical_observation'], sort_keys=True))
    return '\n'.join(lines)
