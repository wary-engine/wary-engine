"""Portable accepted-record exchange. Never runs extraction or imports peer graph state.

Bundles are directories of hashed payloads, not executable archives. Imports use
the ordinary admission and records projector in child processes, keeping all
canonical identity, prefix, graphability and destination guards intact.
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
import sys
import tempfile

SCHEMA = 'wary-record-exchange-v1'
RECEIPT = 'wary-record-exchange-import-v1'


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def atomic_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + '.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _is_redirected(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junc = getattr(path, 'is_junction', None)
    if callable(is_junc):
        try:
            if is_junc():
                return True
        except OSError:
            pass
    if os.name == 'nt':
        try:
            st = os.lstat(path)
            tag = getattr(st, 'st_reparse_tag', 0)
            if tag in (
                getattr(stat, 'IO_REPARSE_TAG_SYMLINK', 0xA000000C),
                getattr(stat, 'IO_REPARSE_TAG_MOUNT_POINT', 0xA0000003),
            ):
                return True
        except OSError:
            return False
    return False


def member(root: Path, name: str) -> Path:
    # Reject Windows aliases even on POSIX; never follow links off the bundle.
    rel = PurePosixPath(name)
    if (not name or '\\' in name or ':' in name or rel.is_absolute()
            or any(p in ('', '.', '..') or p.endswith(('.', ' ')) for p in name.split('/'))):
        raise ValueError('unsafe bundle member')
    result = root.joinpath(*rel.parts)
    if not result.resolve().is_relative_to(root.resolve()) or any(_is_redirected(p) for p in (result, *result.parents) if p != root.parent):
        raise ValueError('redirected bundle member')
    return result


def _require_exchange_screen(screen_path: Path | None):
    from wary.intake import scrub
    if screen_path is not None and not Path(screen_path).is_file():
        raise ValueError('screen list does not exist')
    rules = scrub.ScreenList.load(screen_path)
    policy = rules.effective_policy(allow_empty=False)
    if policy == 'override_env':
        raise scrub.ScreenConfigurationError(
            'Record exchange requires active screening rules in data/screen.txt or explicit local confirmation '
            '(`policy: no-confidential-rules`); ambient WARY_ALLOW_NO_SCREEN_RULES is not accepted for exchange.'
        )
    if policy not in ('rules_active', 'owner_confirmed_empty'):
        rules.require_active_rules(allow_empty=False)
    return rules, policy


def _screen(raw: str, item: dict, artifact: dict, screen_path: Path | None):
    from wary.intake import scrub
    screen, policy = _require_exchange_screen(screen_path)
    match = scrub.screen_source(dict(item, raw=raw), screen, cleaned=item['cleaner'](item['raw']))
    if match.flagged or scrub.screen(json.dumps(artifact, ensure_ascii=False), screen).flagged:
        raise ValueError('source or accepted records flagged by local screening; transfer refused')
    return policy


def source_item(source: Path, *, kind: str, ref: str, conversation_id=None):
    """Parse the exact bytes through the same adapter admission/projector use."""
    from wary.intake import owner, personal_sources as personal
    data = source.read_bytes()
    raw = personal.decode_source_bytes(data, path=source)
    entry = dict(path=str(source.resolve()), kind=personal.KIND_BY_CLI[kind], ref=ref,
        sha256=sha(data), approved_by=owner.owner_name(), approved_at=datetime.now(timezone.utc).isoformat())
    if conversation_id:
        entry['conversation_id'] = conversation_id
    entry['native_session_id'] = personal._session(raw, entry, source)
    # The adapter owns export selection, time/role parsing, and evidence regions.
    with tempfile.TemporaryDirectory(prefix='wary-source-check-') as scratch:
        manifest = Path(scratch) / 'admissions.json'
        manifest.write_text(json.dumps(dict(version=1, sources=[entry])), encoding='utf-8')
        item = next(personal.sources([ref], manifest=manifest))
    if item.get('source_error'):
        raise ValueError(item['source_error'])
    return item


def validate_pair(artifact_path: Path, source: Path, kind: str, *, conversation_id=None, screen_path=None):
    from wary.graph import records
    artifact = records.load_artifact(artifact_path)
    item = source_item(source, kind=kind, ref=artifact['ref'], conversation_id=conversation_id)
    blocks = item['dialogue'](item['raw'])
    records.verify_source_pin(item, artifact, blocks)
    checked = records.validate(artifact, [dict(b, n=n) for n, b in enumerate(blocks, 1)])
    if checked['problems']:
        raise ValueError('accepted records fail evidence/contract validation')
    from wary.intake.personal_sources import decode_source_bytes
    _screen(decode_source_bytes(source.read_bytes(), path=source), item, artifact, screen_path)
    return artifact, item


def export_records(*, accepted: Path, source: Path, kind: str, machine: str, out: Path,
                   conversation_id=None, screen_path=None):
    from wary.graph import records
    from wary.intake import owner
    accepted, source, out = accepted.resolve(), source.resolve(), out.resolve()
    artifact, item = validate_pair(accepted, source, kind, conversation_id=conversation_id, screen_path=screen_path)
    if out.exists():
        raise ValueError('use a new bundle directory; existing transfers are immutable')
    payloads = {'source/' + source.name: source.read_bytes(), 'run/combined/source/accepted.json': accepted.read_bytes()}
    if 'source_pin' not in artifact:
        # Preserve legacy stage layout and unchanged artifact digest. No invented pin.
        records._legacy_receipt(artifact)
        for layer in (artifact.get('layers') or ['governing']):
            stage = accepted.parents[2] / layer / accepted.parent.name if artifact.get('layers') else accepted.parent
            for name in ('accepted.json', 'messages.json', 'meta.json', 'run.json', 'records.json', 'review-edits.json'):
                path = stage / name
                if path.is_file():
                    payloads[f'run/{layer}/source/{name}'] = path.read_bytes()
        if not artifact.get('layers'):
            payloads.update({f'run/combined/source/{name}': data for name, data in
                ((p.name, p.read_bytes()) for p in accepted.parent.iterdir() if p.name in
                 ('messages.json', 'meta.json', 'run.json', 'records.json', 'review-edits.json'))})
    manifest = dict(schema=SCHEMA, machine=machine, created_at=datetime.now(timezone.utc).isoformat(),
        owner=dict(name=owner.owner_name(), role=owner.owner_role(), schema_prefix=owner.schema_prefix()),
        ref=artifact['ref'], revision=records.digest(json.dumps(artifact, sort_keys=True)),
        records=len(artifact['records']), kind=kind, conversation_id=conversation_id,
        source='source/' + source.name, accepted='run/combined/source/accepted.json',
        files={name: dict(sha256=sha(data), bytes=len(data)) for name, data in payloads.items()})
    # Screen every copied witness, not just the accepted record body.
    from wary.intake import scrub
    rules, screen_policy = _require_exchange_screen(screen_path)
    if scrub.screen(json.dumps(manifest, ensure_ascii=False), rules).flagged:
        raise ValueError('bundle metadata flagged by local screening; transfer refused')
    # The exact source has its own complete-byte, locally authorized screen in
    # validate_pair and again in verify_bundle. No grant travels in the bundle.
    if any(scrub.screen(data.decode('utf-8-sig'), rules).flagged for name, data in payloads.items()
           if name != manifest['source']):
        raise ValueError('stage witness flagged by local screening; transfer refused')
    out.parent.mkdir(parents=True, exist_ok=True)
    temp = Path(tempfile.mkdtemp(prefix=out.name + '.', dir=out.parent))
    try:
        for name, data in payloads.items():
            path = member(temp, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        atomic_json(temp / 'manifest.json', manifest)
        verify_bundle(temp, screen_path=screen_path)
        temp.rename(out)
    finally:
        if temp.exists():
            shutil.rmtree(temp)
    return dict(status='exported', bundle=str(out), ref=manifest['ref'], revision=manifest['revision'],
                records=manifest['records'], screen_policy=screen_policy)


def verify_bundle(bundle: Path, *, screen_path=None):
    from wary.graph import records
    from wary.intake import owner, scrub
    bundle = bundle.resolve()
    manifest = read_json(bundle / 'manifest.json')
    if manifest.get('schema') != SCHEMA or not isinstance(manifest.get('files'), dict):
        raise ValueError('unknown or malformed exchange manifest')
    if manifest.get('owner') != dict(name=owner.owner_name(), role=owner.owner_role(), schema_prefix=owner.schema_prefix()):
        raise ValueError('bundle owner or record schema differs from this installation')
    actual = set()
    for path in bundle.rglob('*'):
        if _is_redirected(path):
            raise ValueError('bundle contains a redirected member')
        if path.is_file():
            actual.add(path.relative_to(bundle).as_posix())
    # Local import logs/receipts are outside the transferred, hashed payload.
    allowed = {'manifest.json', 'import-receipt.json', 'admission.log', 'projection.log'}
    if actual - set(manifest['files']) - allowed:
        raise ValueError('bundle contains unlisted payloads')
    verified_payloads: dict[str, bytes] = {}
    for name, check in manifest['files'].items():
        path = member(bundle, name)
        data = path.read_bytes()
        if sha(data) != check['sha256'] or len(data) != check['bytes']:
            raise ValueError('bundle payload hash/size mismatch')
        verified_payloads[name] = data
    rules, _screen_policy = _require_exchange_screen(screen_path)
    if scrub.screen(json.dumps(manifest, ensure_ascii=False), rules).flagged:
        raise ValueError('bundle metadata flagged by destination screening')
    for name, data in verified_payloads.items():
        if (name != manifest['source']
                and scrub.screen(data.decode('utf-8-sig'), rules).flagged):
            raise ValueError('bundle witness flagged by destination screening')
    for name in (manifest['source'], manifest['accepted']):
        if name not in manifest['files']:
            raise ValueError('unlisted source or accepted artifact')
    artifact, item = validate_pair(member(bundle, manifest['accepted']), member(bundle, manifest['source']),
        manifest['kind'], conversation_id=manifest.get('conversation_id'), screen_path=screen_path)
    if artifact['ref'] != manifest['ref'] or records.digest(json.dumps(artifact, sort_keys=True)) != manifest['revision']:
        raise ValueError('accepted artifact differs from manifest identity')
    return manifest, artifact, item


def canonical_rows(group):
    from wary.graph import records
    path = records.record_path(group)
    if not path.exists():
        return []
    # A damaged/torn ledger must not become evidence that a source is new.
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]


def import_plan(manifest, artifact, item, *, group):
    """Hold competing revisions; allow only new sources or native append increments."""
    from wary.graph import records
    from wary.intake import personal_sources as personal
    history = [r for r in canonical_rows(group) if r['ref'] == manifest['ref']]
    latest = {r['revision']: r for r in history}
    if any(r['status'] != 'committed' and r['revision'] != manifest['revision'] for r in latest.values()):
        raise ValueError('another source revision has an incomplete canonical projection')
    rows = [r for r in history if r['status'] == 'committed']
    if any(r['revision'] == manifest['revision'] for r in rows):
        return 'already_committed'
    if rows:
        pin = artifact.get('source_pin') or {}
        if not pin.get('new_messages'):
            raise ValueError('competing source revision: canonical reconciliation required')
    current = next(personal.sources([manifest['ref']]), None)
    if current is not None:
        if current.get('source_error'):
            raise ValueError('canonical admission needs repair before import')
        from wary.extract.prepare import dialogue_sha256
        old, new = current['dialogue'](current['raw']), item['dialogue'](item['raw'])
        if len(new) < len(old) or dialogue_sha256(old) != dialogue_sha256(new[:len(old)]):
            raise ValueError('incoming conversation is older or diverges from canonical admission')
    return 'ready'


def _run(module, args, env, log):
    result = subprocess.run([sys.executable, '-B', '-m', module, *map(str, args)], env=env,
        capture_output=True, text=True, encoding='utf-8', errors='replace')
    log.write_text(result.stdout + '\n' + result.stderr, encoding='utf-8')
    rows = []
    for line in result.stdout.splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            pass
    if result.returncode:
        # Keep evidence/paths in private run files, not arbitrary child stderr in chat.
        raise ValueError(f'{module} refused import (exit {result.returncode}); inspect private import log')
    return rows


def graph_preflight(group, artifact, item, *, registry, duplicate):
    """Read actual episodes/records; a checkpoint alone cannot acknowledge a transfer."""
    from wary.extract import runtime_profile
    from wary.graph import records, projector, projection_target
    from wary.intake import owner
    from neo4j import GraphDatabase, AsyncGraphDatabase
    cfg = owner.neo4j_settings()
    uri, database = runtime_profile.canonical_target(cfg['uri'], cfg['database'])
    projection_target.check(records.record_path(group).parent, cfg)
    blocks = item['dialogue'](item['raw'])
    parts = projector.episode_parts(blocks, 0)
    expected = {records.ident(group, 'episode', owner.EP_PREFIX + records.digest(item['ref']) + ':'
        + str(p['position']) + ':' + records.digest(p['body'])): p['body'] for p in parts}
    pin = artifact.get('source_pin') or {}
    revision = records.digest(json.dumps(artifact, sort_keys=True))
    history = [r for r in canonical_rows(group) if r['ref'] == item['ref']]
    resuming = bool(history and history[-1]['revision'] == revision and history[-1]['status'] == 'planned')
    if pin.get('new_messages') and not duplicate and not resuming:
        from wary.extract.increment import episode_delta
        async def check_delta():
            async with AsyncGraphDatabase.driver(uri, auth=(cfg['user'], cfg['password'])) as driver:
                class Reader:
                    async def execute_query(self, query, **params):
                        return await driver.execute_query(query, parameters_=params, database_=database, routing_='r')
                fresh = await episode_delta(Reader(), group, item['ref'], parts, blocks)
                if fresh != pin['new_messages']:
                    raise ValueError('incoming increment overlaps or diverges from canonical graph coverage')
        asyncio.run(check_delta())
    if not duplicate:
        return
    ids = {f"{records.digest(item['ref'])[:16]}:{revision[:12]}:{r['key']}": r['statement'] for r in artifact['records']}
    with GraphDatabase.driver(uri, auth=(cfg['user'], cfg['password']), connection_timeout=5) as driver:
        with driver.session(database=database, default_access_mode='READ') as session:
            rows = session.run(owner.schema_text(
                'MATCH ()-[r:RELATES_TO {group_id:$group,wary_revision:$revision,wary_source_ref:$ref}]->() '
                'WHERE r.wary_record_id IN $ids RETURN r.wary_record_id AS id, r.fact AS fact, '
                'r.wary_committed AS committed, r.episodes AS episodes'),
                group=group, revision=revision, ref=item['ref'], ids=list(ids)).data()
            if len(rows) != len(ids) or {r['id']: r['fact'] for r in rows} != ids or any(r['committed'] is not True for r in rows):
                raise ValueError('canonical checkpoint lacks matching committed graph records')
            cited = {ep for r in rows for ep in (r['episodes'] or [])}
            if ids and not cited:
                raise ValueError('canonical records have no source evidence')
            if not ids:
                selected = set(pin.get('new_messages') or range(1, len(blocks) + 1))
                native = {blocks[n-1]['id'] for n in selected}
                cited = {u for u, p in zip(expected, parts) if p['messages'] and p['messages'][0] in native}
            if not cited <= set(expected):
                raise ValueError('canonical records cite unexpected source episodes')
            episodes = session.run(owner.schema_text(
                'MATCH (e:Episodic {group_id:$group}) WHERE e.uuid IN $ids '
                'RETURN e.uuid AS id,e.content AS body,e.wary_committed AS committed'),
                group=group, ids=list(cited)).data()
            if ({e['id']: e['body'] for e in episodes} != {u: expected[u] for u in cited}
                    or any(e['committed'] is not True for e in episodes)):
                raise ValueError('canonical source evidence is missing or changed')
    row = next(r for r in reversed(canonical_rows(group)) if r['ref'] == item['ref']
        and r['revision'] == revision and r['status'] == 'committed')
    if records.complete_identity(row, registry=registry, check_only=True):
        raise ValueError('canonical identity assignment is incomplete; resume identity completion first')


def import_records(*, bundle: Path, group: str, registry: Path, apply=False,
                   profile='local', screen_path=None, ledger=None, dollars=None, calls=None):
    from wary.graph import records
    from wary.intake import owner
    from wary.extract import runtime_profile
    runtime_profile.configure(profile)
    manifest, artifact, item = verify_bundle(bundle, screen_path=screen_path)
    _, screen_policy = _require_exchange_screen(screen_path)
    caps = (ledger, dollars, calls)
    if any(x is not None for x in caps) and (not all(x is not None for x in caps)
            or not math.isfinite(dollars) or dollars < 0 or calls < 1):
        raise ValueError('supply --ledger, nonnegative --dollars and positive --calls together')
    if profile == 'api' and not all(x is not None for x in caps):
        raise ValueError('API projection requires an explicit shared embedding budget')
    records.dev_group(group)
    status = import_plan(manifest, artifact, item, group=group)
    receipt = dict(schema=RECEIPT, ref=manifest['ref'], revision=manifest['revision'], group=group,
                   source_machine=manifest['machine'], status=status if apply else 'preview', next=status,
                   screen_policy=screen_policy)
    if not apply:
        return receipt
    # The group writer lock covers the canonical admission comparison and projection.
    from wary.extract.ingest import group_lock
    with group_lock(group) as token:
        manifest, artifact, item = verify_bundle(bundle, screen_path=screen_path)
        status = import_plan(manifest, artifact, item, group=group)
        graph_preflight(group, artifact, item, registry=registry, duplicate=status == 'already_committed')
        store = owner.ROOT / 'data' / 'sources' / 'record-exchange' / manifest['revision'][:16]
        if store.exists():
            saved, _, _ = verify_bundle(store, screen_path=screen_path)
            if (saved['ref'] != manifest['ref'] or saved['revision'] != manifest['revision']
                    or saved['files'][saved['source']]['sha256'] != manifest['files'][manifest['source']]['sha256']):
                raise ValueError('existing private import differs from incoming bundle')
            manifest = saved
        else:
            store.parent.mkdir(parents=True, exist_ok=True)
            # Copy only the checked manifest and payloads; no peer receipts/logs.
            temporary = Path(tempfile.mkdtemp(prefix='.import-', dir=store.parent))
            try:
                for name in ['manifest.json', *manifest['files']]:
                    target = member(temporary, name)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(member(bundle.resolve(), name), target)
                verify_bundle(temporary, screen_path=screen_path)
                temporary.rename(store)
            finally:
                if temporary.exists():
                    shutil.rmtree(temporary)
        env = dict(os.environ, WARY_LOCAL_SOURCES='personal', WARY_GROUP_ID=group,
                   WARY_IDENTITY_REGISTRY=str(registry.resolve()), WARY_INGEST_LOCK_TOKEN=token)
        if screen_path is not None:
            env['WARY_SCRUB_PATH'] = str(Path(screen_path).expanduser().resolve())
        for key in ('WARY_LIVE_SOURCE_PIN', 'WARY_PERSONAL_SOURCE_PIN', 'WARY_SOURCE_SNAPSHOT'):
            env.pop(key, None)
        if status != 'already_committed':
            args = ['--kind', manifest['kind'], '--path', member(store, manifest['source']), '--ref', manifest['ref'], '--approve']
            if manifest.get('conversation_id'):
                args += ['--conversation-id', manifest['conversation_id']]
            _run('wary.intake.admit', args, env, store / 'admission.log')
            args = ['--profile', profile, '--group', group, '--allow-load', '--ref', manifest['ref'], '--records', member(store, manifest['accepted'])]
            if ledger is not None:
                args += ['--ledger', ledger, '--dollars', dollars, '--calls', calls]
            rows = _run('wary.graph.projector', args, env, store / 'projection.log')
            if not any(r.get('status') == 'records_committed' and r.get('revision') == manifest['revision'] for r in rows):
                raise ValueError('projector returned without a matching committed revision')
            status = 'records_committed'
        receipt.update(status=status, next='canonical_snapshot', checked_at=datetime.now(timezone.utc).isoformat())
        atomic_json(store / 'import-receipt.json', receipt)
    return receipt


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0].startswith('snapshot-'):
        from wary.graph import snapshot_exchange
        return snapshot_exchange.main([argv[0].removeprefix('snapshot-'), *argv[1:]])
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    exp = sub.add_parser('export', help='Package one accepted artifact with its exact source evidence')
    exp.add_argument('--accepted', type=Path, required=True)
    exp.add_argument('--source', type=Path, required=True)
    from wary.intake.admit import KIND_CHOICES
    exp.add_argument('--kind', choices=KIND_CHOICES, required=True)
    exp.add_argument('--machine', required=True)
    exp.add_argument('--out', type=Path, required=True)
    exp.add_argument('--conversation-id')
    imp = sub.add_parser('import', help='Preview or import into the canonical graph without extraction')
    imp.add_argument('--bundle', type=Path, required=True)
    imp.add_argument('--group', required=True)
    imp.add_argument('--registry', type=Path, required=True)
    imp.add_argument('--apply', action='store_true')
    imp.add_argument('--profile', choices=('local', 'api'), default='local')
    imp.add_argument('--ledger', type=Path)
    imp.add_argument('--dollars', type=float)
    imp.add_argument('--calls', type=int)
    for name in ('snapshot-export', 'snapshot-preflight-consumer', 'snapshot-restore', 'snapshot-rollback', 'snapshot-readback'):
        sub.add_parser(name, help='Canonical native snapshot operation (use --help for options)')
    for command in (exp, imp):
        command.add_argument('--screen-path', type=Path)
    args = vars(parser.parse_args(argv))
    command = args.pop('command')
    try:
        result = export_records(**args) if command == 'export' else import_records(**args)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        print(json.dumps(dict(status='held', error=str(exc)[:300])), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
