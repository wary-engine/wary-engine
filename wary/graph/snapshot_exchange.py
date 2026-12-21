"""Portable native graph refresh preserving graph UUIDs and matching Wary state.

Capture the canonical dump with the existing native-maintenance procedure while
writers remain held. Export packages that dump and matching state. Restore runs
only against a stopped consumer, saves a native rollback dump and exact companion
state, then loads through neo4j-admin. Service restart and evidence readback are
explicit subsequent checks; a successful offline load is not live readiness.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
from collections import Counter
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import shutil
import socket
import stat
import subprocess
import tempfile

from wary.intake.process_lock import locked

FORMAT = 'wary-native-snapshot-v1'
STATE_NAMES = ('projection', 'registry', 'ingestion')


def redirected(path: Path) -> bool:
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


def sha(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def read_json(path: Path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def save_json(path: Path, value) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=path.name + '.', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
            json.dump(value, stream, indent=2, ensure_ascii=False)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def files(directory: Path) -> dict:
    if redirected(Path(directory)):
        raise ValueError('snapshot state cannot be redirected')
    directory = Path(directory).resolve(strict=True)
    result = {}
    for path in sorted(directory.rglob('*')):
        if redirected(path):
            raise ValueError('snapshot state cannot contain filesystem redirects')
        if path.is_file() and not path.name.endswith('.lock'):
            result[path.relative_to(directory).as_posix()] = dict(bytes=path.stat().st_size, sha256=sha(path))
    return result


def revisions(path: Path) -> set[tuple[str, str]]:
    latest = {}
    for line in Path(path).read_bytes().splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        key = row['ref'], row['revision']
        if not all(isinstance(value, str) and value for value in key):
            raise ValueError('projection contains invalid source/revision identity')
        latest[key] = row['status']
    if any(status == 'planned' for status in latest.values()):
        raise ValueError('projection has unfinished revisions; settle them before refresh')
    return {key for key, status in latest.items() if status == 'committed'}


def _new_directory(out: Path) -> Path:
    out = Path(out).resolve()
    if out.exists():
        raise ValueError('use a new snapshot/rollback directory')
    # These bundles contain personal memory and must stay outside tracked files.
    for parent in (out, *out.parents):
        if (parent / '.git').exists():
            check = subprocess.run(['git', '-C', str(parent), 'check-ignore', '-q', '--', str(out / 'snapshot.json')],
                                   capture_output=True)
            if check.returncode:
                raise ValueError('snapshot destination is visible to Git')
            break
    out.mkdir(parents=True)
    return out


def _state_paths(projection, registry, ingestion) -> dict[str, Path]:
    if any(redirected(Path(path)) for path in (projection, registry, ingestion)):
        raise ValueError('companion state paths cannot be redirected')
    selected = dict(zip(STATE_NAMES, (Path(projection).resolve(strict=True), Path(registry).resolve(strict=True),
                                    Path(ingestion).resolve(strict=True))))
    if any(not path.is_dir() for path in selected.values()):
        raise ValueError('companion state paths must be existing directories')
    paths = list(selected.values())
    if any(a == b or a.is_relative_to(b) or b.is_relative_to(a) for i, a in enumerate(paths) for b in paths[i + 1:]):
        raise ValueError('companion state directories must be distinct and non-nested')
    return selected


def _copy_state(selected: dict[str, Path], out: Path) -> dict:
    inventory = {}
    for kind, source in selected.items():
        before = files(source)
        destination = out / 'state' / kind
        destination.mkdir(parents=True)
        for rel in before:
            target = destination / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / rel, target)
        if files(source) != before or files(destination) != before:
            raise ValueError('companion state changed during snapshot copy')
        inventory[kind] = before
    return inventory


def graph_witness(profile: dict, group: str) -> dict:
    """Read every graph property through the existing backup exporter, without writes."""
    from neo4j import GraphDatabase
    from wary.graph import backup
    from wary.intake import owner
    from wary.extract.runtime_profile import canonical_target
    uri, database = canonical_target(profile['uri'], profile['database'])
    config = owner.neo4j_settings()
    with GraphDatabase.driver(uri, auth=(config['user'], config['password']), connection_timeout=5) as driver:
        with driver.session(database=database, default_access_mode='READ') as session:
            groups = session.run('MATCH (n) RETURN DISTINCT n.group_id AS group').data()
            names = {row['group'] for row in groups}
            if group not in names or any(not isinstance(name, str) or not name for name in names):
                raise ValueError('native exchange cannot witness missing primary groups or ungrouped nodes')
            all_groups = {name: _group_witness(session.execute_read(backup.export, name)) for name in sorted(names)}
            node_count = session.run('MATCH (n) RETURN count(n) AS count').single()['count']
            relationship_count = session.run('MATCH ()-[r]->() RETURN count(r) AS count').single()['count']
            if (sum(value['node_count'] for value in all_groups.values()) != node_count or
                    sum(value['relationship_count'] for value in all_groups.values()) != relationship_count):
                raise ValueError('group witnesses do not account for the entire native database')
    return dict(all_groups[group], groups=sorted(all_groups), database_groups=all_groups)


def _group_witness(graph: dict) -> dict:
    from wary.graph import backup
    from wary.intake import owner
    if not graph['nodes']:
        raise ValueError('cannot witness an empty canonical graph')
    fingerprint = json.dumps(backup.graph_fingerprint(graph), ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    committed = Counter()
    for edge in graph['relationships']:
        props = edge['props']
        if (edge['type'] == 'RELATES_TO' and props.get(owner.prop('committed')) is True
                and props.get(owner.prop('revision')) and props.get(owner.prop('source_ref'))):
            committed[props[owner.prop('source_ref')], props[owner.prop('revision')]] += 1
    episodes = Counter(n['props'].get(owner.prop('source_ref')) for n in graph['nodes'] if 'Episodic' in n['labels'])
    return dict(sha256=hashlib.sha256(fingerprint).hexdigest(), counts=backup.counts(graph),
                node_count=len(graph['nodes']), relationship_count=len(graph['relationships']),
                episode_sources=[dict(source_ref=ref, episodes=count)
                                 for ref, count in sorted((ref, count) for ref, count in episodes.items() if ref)],
                committed_revisions=[dict(ref=ref, revision=rev, edges=count)
                                     for (ref, rev), count in sorted(committed.items())])


def protect_side_groups(profile: dict, ingestion: Path, primary: str, current: dict, incoming: dict) -> None:
    """Only unchanged canonical side groups may be replaced by a native whole-DB load."""
    actual, future = current['database_groups'], incoming['database_groups']
    baseline_path = Path(ingestion) / 'snapshot-baseline.json'
    baseline = {}
    if baseline_path.is_file():
        value = read_json(baseline_path)
        if (value.get('format') != FORMAT + '-baseline' or value.get('profile') != profile or
                not isinstance(value.get('snapshot_sha256'), str) or len(value['snapshot_sha256']) != 64 or
                not isinstance(value.get('database_groups'), dict)):
            raise ValueError('local snapshot baseline is malformed or belongs to another target')
        baseline = value['database_groups']
    if set(baseline) - {primary} - set(actual):
        raise ValueError('consumer has a locally deleted non-primary graph group; reconcile the deletion before whole-database refresh')
    for name, witness in actual.items():
        if name == primary:
            continue
        if name not in future or (witness != future[name] and witness != baseline.get(name)):
            raise ValueError('consumer has a new or changed non-primary graph group; preserve or reconcile it before whole-database refresh')


def corroborate_projection(path: Path, witness: dict) -> None:
    committed, planned = {}, {}
    for line in path.read_bytes().splitlines():
        if line.strip():
            row = json.loads(line)
            if row['status'] == 'committed':
                committed[row['ref'], row['revision']] = row
            elif row['status'] == 'planned':
                planned[row['ref'], row['revision']] = row
    graph = {(row['ref'], row['revision']): row['edges'] for row in witness['committed_revisions']}
    episode_counts = {row['source_ref']: row['episodes'] for row in witness.get('episode_sources', [])}
    for key, row in committed.items():
        ids = (planned.get(key) or {}).get('ids') or {}
        count, episodes = ids.get('edges'), ids.get('episodes')
        ref_hash = hashlib.sha256(key[0].encode('utf-8')).hexdigest()
        if (type(count) is not int or count < 0 or graph.get(key, 0) != count or
                type(episodes) is not int or episodes < 1 or episode_counts.get(ref_hash, 0) < episodes):
            raise ValueError('canonical checkpoint is not corroborated by its committed graph records')


def export_snapshot(dump: Path, capture_receipt: Path, *, projection: Path, registry: Path,
                    ingestion: Path, group: str, out: Path, writers_held=False) -> dict:
    if not writers_held:
        raise ValueError('hold graph writers across native capture and state export, then pass --writers-held')
    selected = _state_paths(projection, registry, ingestion)
    output = Path(out).resolve()
    if any(output.is_relative_to(path) or path.is_relative_to(output) for path in selected.values()):
        raise ValueError('snapshot destination must be outside companion state directories')
    dump = Path(dump).resolve(strict=True)
    capture = read_json(capture_receipt)
    if capture.get('sha256', '').lower() != sha(dump) or capture.get('bytes') != dump.stat().st_size:
        raise ValueError('native dump differs from its completed capture receipt')
    profile = read_json(selected['ingestion'] / 'embedding-profile.json')
    if set(profile) != {'uri', 'database', 'embedding'} or not profile['embedding']:
        raise ValueError('missing native graph embedding profile')
    # Check both the captured target binding and all exact local revisions.
    from wary.intake import owner
    target = read_json(selected['projection'] / 'neo4j-target.json')
    if target != {'target_id': owner.neo4j_target_id(profile)}:
        raise ValueError('projection and embedding target bindings disagree')
    out = _new_directory(out)
    with locked(selected['projection'] / 'ingest.lock', timeout=0):
        inventory = sorted(revisions(selected['projection'] / 'projected.jsonl'))
        witness = graph_witness(profile, group)
        corroborate_projection(selected['projection'] / 'projected.jsonl', witness)
        copied = _copy_state(selected, out)
        # This is the source machine's own previous-install witness, not portable state.
        if 'snapshot-baseline.json' in copied['ingestion']:
            (out / 'state/ingestion/snapshot-baseline.json').unlink()
            del copied['ingestion']['snapshot-baseline.json']
        destination = out / 'native' / 'neo4j.dump'
        destination.parent.mkdir()
        shutil.copyfile(dump, destination)
        if sha(destination) != capture['sha256'].lower() or sha(dump) != capture['sha256'].lower():
            raise ValueError('native dump changed while exporting')
        manifest = dict(format=FORMAT, group=group, created_at=datetime.now(timezone.utc).isoformat(),
                        dump=dict(bytes=destination.stat().st_size, sha256=sha(destination)), state=copied,
                        embedding=profile, graph_witness=witness,
                        revisions=[dict(ref=ref, revision=rev) for ref, rev in inventory],
                        writer_hold='operator attested; held across capture and state export')
        save_json(out / 'snapshot.json', manifest)
    verify_snapshot(out)
    return manifest


def verify_snapshot(out: Path) -> dict:
    if redirected(Path(out)):
        raise ValueError('snapshot root cannot be redirected')
    out = Path(out).resolve(strict=True)
    manifest = read_json(out / 'snapshot.json')
    if manifest.get('format') != FORMAT or not isinstance(manifest.get('group'), str) or not manifest['group']:
        raise ValueError('not a native Wary snapshot')
    # Inventory uses re-derived paths, never paths supplied by an untrusted manifest.
    if any(redirected(p) for p in out.rglob('*')):
        raise ValueError('snapshot contains filesystem redirects')
    dump = out / 'native/neo4j.dump'
    if manifest.get('dump') != dict(bytes=dump.stat().st_size, sha256=sha(dump)):
        raise ValueError('snapshot native dump checksum differs')
    if set(manifest.get('state', {})) != set(STATE_NAMES):
        raise ValueError('snapshot companion state inventory is incomplete')
    for name in STATE_NAMES:
        if files(out / 'state' / name) != manifest['state'][name]:
            raise ValueError('snapshot companion state checksum differs: ' + name)
    expected = [dict(ref=ref, revision=rev) for ref, rev in sorted(revisions(out / 'state/projection/projected.jsonl'))]
    if manifest.get('revisions') != expected:
        raise ValueError('snapshot revision inventory differs from its checkpoint')
    profile = read_json(out / 'state/ingestion/embedding-profile.json')
    if manifest.get('embedding') != profile or set(profile) != {'uri', 'database', 'embedding'} or not profile['embedding']:
        raise ValueError('snapshot embedding binding differs')
    from wary.intake import owner
    if read_json(out / 'state/projection/neo4j-target.json') != {'target_id': owner.neo4j_target_id(profile)}:
        raise ValueError('snapshot graph target binding differs')
    if not isinstance(manifest.get('graph_witness'), dict) or not manifest['graph_witness'].get('sha256'):
        raise ValueError('snapshot lacks its source graph witness')
    witness = manifest['graph_witness']
    if (not isinstance(witness.get('database_groups'), dict) or manifest['group'] not in witness['database_groups'] or
            witness.get('groups') != sorted(witness['database_groups']) or
            witness['database_groups'][manifest['group']] != {key: value for key, value in witness.items()
                                                            if key not in ('database_groups', 'groups')}):
        raise ValueError('snapshot whole-database group witness differs')
    corroborate_projection(out / 'state/projection/projected.jsonl', manifest['graph_witness'])
    return manifest


def require_offline(port: int) -> None:
    if not 1 <= port <= 65535:
        raise ValueError('invalid consumer Bolt port')
    for host in ('127.0.0.1', '::1'):
        try:
            connection = socket.create_connection((host, port), timeout=0.3)
        except OSError:
            continue
        connection.close()
        raise ValueError('consumer Bolt is listening; stop reader, writers and Neo4j before refresh')


def conf_directory(home: Path, neo4j_conf: Path | None = None) -> Path:
    selected = (Path(neo4j_conf) if neo4j_conf is not None else Path(home) / 'conf').resolve(strict=True)
    if not selected.is_dir():
        raise ValueError('Neo4j configuration must name an existing directory')
    return selected


def require_home_target(home: Path, port: int, *, neo4j_conf: Path | None = None) -> None:
    """Tie the offline check to the actual Neo4j home being overwritten."""
    config = {}
    for line in (conf_directory(home, neo4j_conf) / 'neo4j.conf').read_text(encoding='utf-8-sig').splitlines():
        if line.strip() and not line.lstrip().startswith('#') and '=' in line:
            key, value = line.split('=', 1)
            if key.strip() not in ('server.bolt.listen_address', 'server.default_listen_address'):
                continue
            if key.strip() in config:
                raise ValueError('duplicate Neo4j target setting')
            config[key.strip()] = value.strip()
    address = os.environ.get('NEO4J_server_bolt_listen__address') or config.get('server.bolt.listen_address', ':7687')
    host, actual_port = address.rsplit(':', 1)
    host = host.strip('[]') or config.get('server.default_listen_address', 'localhost')
    if int(actual_port) != port or (host != 'localhost' and not ipaddress.ip_address(host).is_loopback):
        raise ValueError('selected Neo4j home Bolt target differs from the consumer offline check')


def _admin(home: Path, args: list[str], *, log: Path, neo4j_conf: Path | None = None) -> None:
    home = Path(home).resolve(strict=True)
    executable = home / 'bin' / ('neo4j-admin.bat' if os.name == 'nt' else 'neo4j-admin')
    if not executable.is_file():
        raise ValueError('neo4j-admin is absent from the selected consumer home')
    if os.name == 'nt' and any(any(c in value for c in '&|<>^%!\r\n') for value in [str(executable), *args]):
        raise ValueError('unsupported shell metacharacter in native admin arguments')
    env = dict(os.environ, NEO4J_HOME=str(home), NEO4J_CONF=str(conf_directory(home, neo4j_conf)))
    result = subprocess.run([str(executable), *args], env=env, capture_output=True, text=True,
                            encoding='utf-8', errors='replace',
                            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(result.stdout + '\n' + result.stderr, encoding='utf-8')
    if result.returncode:
        raise ValueError(f'native admin failed (exit {result.returncode}); inspect private log: {log}')


def _replace_state(source: Path, destination: Path, expected: dict) -> None:
    if files(source) != expected:
        raise ValueError('snapshot state changed before restore')
    destination = destination.resolve(strict=True)
    for rel in files(destination):
        path = destination / rel
        if rel not in expected:
            path.unlink()
    for rel in expected:
        target = destination / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / rel, target)
    if files(destination) != expected:
        raise ValueError('restored companion state differs')


def restore_snapshot(out: Path, *, neo4j_home: Path, projection: Path, registry: Path, ingestion: Path,
                     rollback: Path, consumer_receipt: Path, bolt_port=7687, database='neo4j', apply=False,
                     neo4j_conf: Path | None = None) -> dict:
    manifest = verify_snapshot(out)
    selected = _state_paths(projection, registry, ingestion)
    neo4j_conf = conf_directory(neo4j_home, neo4j_conf)
    if any(Path(consumer_receipt).resolve().is_relative_to(path) for path in selected.values()):
        raise ValueError('consumer preflight receipt must be outside companion state')
    out = Path(out).resolve()
    if any(out.is_relative_to(path) or path.is_relative_to(out) for path in selected.values()):
        raise ValueError('snapshot must be outside consumer companion state')
    rollback_path = Path(rollback).resolve()
    if rollback_path == out or rollback_path.is_relative_to(out) or out.is_relative_to(rollback_path):
        raise ValueError('rollback and canonical snapshot directories must be separate')
    if database != 'neo4j':
        raise ValueError('native exchange currently supports the standard neo4j database only')
    local = revisions(selected['projection'] / 'projected.jsonl')
    canonical = {(row['ref'], row['revision']) for row in manifest['revisions']}
    if local - canonical:
        raise ValueError(f'canonical snapshot lacks {len(local - canonical)} local committed revision(s); import records on the canonical host first')
    profile = read_json(selected['ingestion'] / 'embedding-profile.json')
    if profile['embedding'] != manifest['embedding']['embedding']:
        raise ValueError('consumer embedding space differs from canonical snapshot')
    from wary.extract.runtime_profile import canonical_target
    uri, name = canonical_target(profile['uri'], profile['database'])
    from urllib.parse import urlsplit
    if name != database or urlsplit(uri).port != bolt_port:
        raise ValueError('consumer embedding target differs from the requested offline target')
    from wary.intake import owner
    if read_json(selected['projection'] / 'neo4j-target.json') != {'target_id': owner.neo4j_target_id(profile)}:
        raise ValueError('consumer graph target binding differs')
    if selected['projection'].name != manifest['group']:
        raise ValueError('consumer projection group differs from canonical group; native UUIDs must remain unchanged')
    approved = read_json(consumer_receipt)
    if (approved.get('format') != FORMAT + '-consumer-preflight' or approved.get('group') != manifest['group'] or
            approved.get('snapshot_sha256') != sha(out / 'snapshot.json') or approved.get('profile') != profile or
            approved.get('neo4j_home') != str(Path(neo4j_home).resolve()) or
            approved.get('neo4j_conf') != str(neo4j_conf) or
            approved.get('state') != {key: files(path) for key, path in selected.items()} or
            manifest['group'] not in approved.get('graph', {}).get('groups', [])):
        raise ValueError('consumer preflight receipt does not match this snapshot, graph target and current state')
    protect_side_groups(profile, selected['ingestion'], manifest['group'], approved['graph'], manifest['graph_witness'])
    require_offline(bolt_port)
    require_home_target(neo4j_home, bolt_port, neo4j_conf=neo4j_conf)
    result = dict(status='review_only', group=manifest['group'], local_revisions=len(local),
                  canonical_revisions=len(canonical), rollback=str(Path(rollback).resolve()))
    if not apply:
        return result
    rollback = _new_directory(rollback)
    if any(rollback.is_relative_to(path) or path.is_relative_to(rollback) for path in selected.values()):
        raise ValueError('rollback directory must be outside companion state')
    with ExitStack() as stack:
        for path in selected.values():
            stack.enter_context(locked(path / 'ingest.lock', timeout=0))
        require_offline(bolt_port)
        if revisions(selected['projection'] / 'projected.jsonl') - canonical:
            raise ValueError('local revisions changed after preflight; import records on the canonical host first')
        saved = _copy_state(selected, rollback)
        (rollback / 'native').mkdir()
        _admin(neo4j_home, ['database', 'dump', database, '--to-path=' + str(rollback / 'native')], log=rollback / 'dump.log',
               neo4j_conf=neo4j_conf)
        saved_dump = rollback / 'native/neo4j.dump'
        saved_manifest = dict(format=FORMAT + '-rollback', group=manifest['group'], state=saved,
                              dump=dict(bytes=saved_dump.stat().st_size, sha256=sha(saved_dump)),
                              target={key: str(value) for key, value in selected.items()},
                              neo4j_home=str(Path(neo4j_home).resolve()), neo4j_conf=str(neo4j_conf),
                              bolt_port=bolt_port, database=database)
        save_json(rollback / 'rollback.json', saved_manifest)
        try:
            require_offline(bolt_port)
            verify_snapshot(out)
            _admin(neo4j_home, ['database', 'load', database, '--from-path=' + str(out / 'native'), '--overwrite-destination=true'],
                   log=rollback / 'load.log', neo4j_conf=neo4j_conf)
            for kind, target in selected.items():
                _replace_state(out / 'state' / kind, target, manifest['state'][kind])
            # A snapshot's local DB address is not the consumer's DB identity.
            save_json(selected['ingestion'] / 'embedding-profile.json', profile)
            save_json(selected['projection'] / 'neo4j-target.json', {'target_id': owner.neo4j_target_id(profile)})
        except BaseException:
            # The native rollback and state remain available even if rollback itself fails.
            rollback_snapshot(rollback, apply=True, neo4j_home=neo4j_home, neo4j_conf=neo4j_conf, **selected)
            raise
    result.update(status='restored_offline_readback_required', restart_required=True,
                  rollback_preserved=True, native_uuids_preserved=True)
    save_json(rollback / 'refresh.json', result)
    return result


def rollback_snapshot(out: Path, *, apply=False, neo4j_home: Path | None = None,
                      projection: Path | None = None, registry: Path | None = None,
                      ingestion: Path | None = None, neo4j_conf: Path | None = None) -> dict:
    out = Path(out).resolve(strict=True)
    saved = read_json(out / 'rollback.json')
    if saved.get('format') != FORMAT + '-rollback':
        raise ValueError('not a native refresh rollback')
    dump = out / 'native/neo4j.dump'
    if saved['dump'] != dict(bytes=dump.stat().st_size, sha256=sha(dump)):
        raise ValueError('rollback native dump differs')
    for kind in STATE_NAMES:
        if files(out / 'state' / kind) != saved['state'][kind]:
            raise ValueError('rollback companion state differs')
    require_offline(saved['bolt_port'])
    saved_conf = Path(saved['neo4j_conf'])
    require_home_target(Path(saved['neo4j_home']), saved['bolt_port'], neo4j_conf=saved_conf)
    if apply:
        if any(value is None for value in (neo4j_home, projection, registry, ingestion)):
            raise ValueError('rollback --apply requires explicit original consumer home and all state paths')
        selected = _state_paths(projection, registry, ingestion)
        if ({key: str(value) for key, value in selected.items()} != saved['target'] or
                str(Path(neo4j_home).resolve()) != saved['neo4j_home'] or
                str(conf_directory(neo4j_home, neo4j_conf)) != saved['neo4j_conf']):
            raise ValueError('rollback targets differ from explicitly selected consumer paths')
        _admin(Path(saved['neo4j_home']), ['database', 'load', saved['database'],
                                         '--from-path=' + str(out / 'native'), '--overwrite-destination=true'],
               log=out / 'rollback-load.log', neo4j_conf=saved_conf)
        for kind in STATE_NAMES:
            _replace_state(out / 'state' / kind, Path(saved['target'][kind]), saved['state'][kind])
    return dict(status='rollback_offline_readback_required' if apply else 'review_only', restart_required=bool(apply))


def readback_snapshot(out: Path, *, ingestion: Path) -> dict:
    """After normal consumer startup, prove the complete graph matches the source."""
    manifest = verify_snapshot(out)
    profile = read_json(Path(ingestion) / 'embedding-profile.json')
    if profile['embedding'] != manifest['embedding']['embedding']:
        raise ValueError('consumer embedding space differs from snapshot')
    actual = graph_witness(profile, manifest['group'])
    if actual != manifest['graph_witness']:
        raise ValueError('consumer graph differs from the canonical snapshot; stop consumer services and restore the saved native rollback before resuming writes')
    save_json(Path(ingestion) / 'snapshot-baseline.json', dict(format=FORMAT + '-baseline', profile=profile,
              snapshot_sha256=sha(Path(out) / 'snapshot.json'), database_groups=actual['database_groups']))
    return dict(status='native_graph_readback_verified', group=manifest['group'], graph=actual,
                reader_hook_check='exercise the consumer reader/hook separately')


def preflight_consumer(out: Path, *, neo4j_home: Path, projection: Path, registry: Path,
                       ingestion: Path, receipt: Path, writers_held=False, neo4j_conf: Path | None = None) -> dict:
    """Run online while writers are held, then stop services before offline restore."""
    if not writers_held:
        raise ValueError('hold consumer writers through online preflight, stop and offline restore')
    manifest = verify_snapshot(out)
    selected = _state_paths(projection, registry, ingestion)
    neo4j_conf = conf_directory(neo4j_home, neo4j_conf)
    if any(Path(receipt).resolve().is_relative_to(path) for path in selected.values()):
        raise ValueError('consumer preflight receipt must be outside companion state')
    if selected['projection'].name != manifest['group']:
        raise ValueError('consumer and canonical group differ')
    profile = read_json(selected['ingestion'] / 'embedding-profile.json')
    if profile['embedding'] != manifest['embedding']['embedding']:
        raise ValueError('consumer embedding space differs')
    local = revisions(selected['projection'] / 'projected.jsonl')
    canonical = {(row['ref'], row['revision']) for row in manifest['revisions']}
    if local - canonical:
        raise ValueError('consumer has untransferred local revisions')
    from urllib.parse import urlsplit
    require_home_target(neo4j_home, urlsplit(profile['uri']).port or 7687, neo4j_conf=neo4j_conf)
    with locked(selected['projection'] / 'ingest.lock', timeout=0):
        before = {key: files(path) for key, path in selected.items()}
        graph = graph_witness(profile, manifest['group'])
        corroborate_projection(selected['projection'] / 'projected.jsonl', graph)
        protect_side_groups(profile, selected['ingestion'], manifest['group'], graph, manifest['graph_witness'])
        if before != {key: files(path) for key, path in selected.items()}:
            raise ValueError('consumer state changed during preflight')
        result = dict(format=FORMAT + '-consumer-preflight', group=manifest['group'],
                      snapshot_sha256=sha(Path(out) / 'snapshot.json'), neo4j_home=str(Path(neo4j_home).resolve()),
                      neo4j_conf=str(neo4j_conf),
                      profile=profile, state=before, graph=graph, writer_hold='operator attested through offline restore')
        save_json(receipt, result)
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    export = sub.add_parser('export')
    export.add_argument('--dump', required=True, type=Path)
    export.add_argument('--capture-receipt', required=True, type=Path)
    export.add_argument('--group', required=True)
    export.add_argument('--out', required=True, type=Path)
    export.add_argument('--writers-held', action='store_true')
    restore = sub.add_parser('restore')
    restore.add_argument('out', type=Path)
    restore.add_argument('--neo4j-home', required=True, type=Path)
    restore.add_argument('--neo4j-conf', type=Path)
    restore.add_argument('--rollback', required=True, type=Path)
    restore.add_argument('--consumer-receipt', required=True, type=Path)
    restore.add_argument('--bolt-port', default=7687, type=int)
    restore.add_argument('--database', default='neo4j')
    restore.add_argument('--apply', action='store_true')
    preflight = sub.add_parser('preflight-consumer')
    preflight.add_argument('out', type=Path)
    preflight.add_argument('--neo4j-home', required=True, type=Path)
    preflight.add_argument('--neo4j-conf', type=Path)
    preflight.add_argument('--receipt', required=True, type=Path)
    preflight.add_argument('--writers-held', action='store_true')
    for command in (export, restore, preflight):
        for name in STATE_NAMES:
            command.add_argument('--' + name, required=True, type=Path)
    rollback = sub.add_parser('rollback')
    rollback.add_argument('out', type=Path)
    rollback.add_argument('--apply', action='store_true')
    rollback.add_argument('--neo4j-home', type=Path)
    rollback.add_argument('--neo4j-conf', type=Path)
    for name in STATE_NAMES:
        rollback.add_argument('--' + name, type=Path)
    readback = sub.add_parser('readback')
    readback.add_argument('out', type=Path)
    readback.add_argument('--ingestion', required=True, type=Path)
    args = vars(parser.parse_args(argv))
    command = args.pop('command')
    try:
        result = {'export': export_snapshot, 'restore': restore_snapshot, 'rollback': rollback_snapshot,
                  'readback': readback_snapshot, 'preflight-consumer': preflight_consumer}[command](**args)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(json.dumps(dict(status='refused', error=str(error)[:500])))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
