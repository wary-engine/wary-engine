"""Native exchange guards using metadata only; live native load is a separate check."""
import hashlib
import json
from pathlib import Path
import socket

import pytest

from wary.graph import snapshot_exchange as exchange
from wary.intake import owner


# Unit-only identity metadata; these guards contain no conversation evidence.
REF = 'codex:native-exchange-unit-metadata'
REVISION = hashlib.sha256(REF.encode()).hexdigest()
GROUP = 'wary-memory'


def json_file(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding='utf-8')


@pytest.fixture
def setup(tmp_path, monkeypatch):
    projection = tmp_path / 'local/projection' / GROUP
    registry = tmp_path / 'local/registry'
    ingestion = tmp_path / 'local/ingestion'
    for directory in (projection, registry, ingestion):
        directory.mkdir(parents=True)
    checkpoint = dict(ref=REF, revision=REVISION, status='committed', written={'edges': 1})
    (projection / 'projected.jsonl').write_text(json.dumps(dict(ref=REF, revision=REVISION, status='planned', ids={'edges': 1, 'episodes': 1})) + '\n' + json.dumps(checkpoint), encoding='utf-8')
    profile = dict(uri='bolt://127.0.0.1:7688', database='neo4j', embedding='nomic-embed-text-v1.5:768')
    json_file(ingestion / 'embedding-profile.json', profile)
    json_file(projection / 'neo4j-target.json', {'target_id': owner.neo4j_target_id(profile)})
    json_file(registry / 'identity.jsonl', {'ref': REF, 'revision': REVISION})
    # Deliberately invalid native bytes: only guard tests mock admin, never claim a real native restore.
    native = tmp_path / 'captured/neo4j.dump'
    native.parent.mkdir()
    native.write_bytes(b'not-a-native-database')
    capture = tmp_path / 'capture.json'
    json_file(capture, dict(bytes=native.stat().st_size, sha256=exchange.sha(native)))
    witness = dict(sha256=hashlib.sha256(REVISION.encode()).hexdigest(), counts={'nodes': 1},
                   episode_sources=[dict(source_ref=hashlib.sha256(REF.encode()).hexdigest(), episodes=1)],
                   committed_revisions=[dict(ref=REF, revision=REVISION, edges=1)])
    witness = dict(witness, groups=[GROUP], database_groups={GROUP: dict(witness)})
    monkeypatch.setattr(exchange, 'graph_witness', lambda *_: witness)
    # Unit tests do not own any real Neo4j port; the listener guard is tested separately.
    monkeypatch.setattr(exchange, 'require_offline', lambda _port: None)
    home = tmp_path / 'neo4j'
    (home / 'conf').mkdir(parents=True)
    (home / 'conf/neo4j.conf').write_text('server.bolt.listen_address=127.0.0.1:7688\n', encoding='utf-8')
    return dict(projection=projection, registry=registry, ingestion=ingestion), native, capture, home, witness


def exported(tmp_path, setup):
    state, native, capture, home, witness = setup
    out = tmp_path / 'snapshot'
    exchange.export_snapshot(native, capture, **state, group=GROUP, out=out, writers_held=True)
    exchange.preflight_consumer(out, **state, neo4j_home=home, receipt=tmp_path / 'preflight.json', writers_held=True)
    return out


def test_export_requires_explicit_writer_hold(tmp_path, setup):
    state, native, capture, *_ = setup
    with pytest.raises(ValueError, match='hold graph writers'):
        exchange.export_snapshot(native, capture, **state, group=GROUP, out=tmp_path / 'snapshot')


def test_snapshot_roundtrip_inventory_and_tamper(tmp_path, setup):
    out = exported(tmp_path, setup)
    assert exchange.verify_snapshot(out)['revisions'] == [dict(ref=REF, revision=REVISION)]
    (out / 'native/neo4j.dump').write_bytes(b'changed')
    with pytest.raises(ValueError, match='checksum differs'):
        exchange.verify_snapshot(out)


def test_companion_extra_file_rejected(tmp_path, setup):
    out = exported(tmp_path, setup)
    (out / 'state/registry/injected.json').write_text('{}', encoding='utf-8')
    with pytest.raises(ValueError, match='checksum differs'):
        exchange.verify_snapshot(out)


def test_pending_projection_blocks_export(tmp_path, setup):
    state, native, capture, *_ = setup
    json_file(state['projection'] / 'projected.jsonl', dict(ref=REF, revision=REVISION, status='planned'))
    with pytest.raises(ValueError, match='unfinished'):
        exchange.export_snapshot(native, capture, **state, group=GROUP, out=tmp_path / 'snapshot', writers_held=True)


def test_stale_checkpoint_not_substituted_for_graph(tmp_path, setup):
    state, native, capture, home, witness = setup
    witness['committed_revisions'] = []
    with pytest.raises(ValueError, match='not corroborated'):
        exchange.export_snapshot(native, capture, **state, group=GROUP, out=tmp_path / 'snapshot', writers_held=True)


def test_consumer_unique_revision_blocks_before_admin(tmp_path, setup, monkeypatch):
    out = exported(tmp_path, setup)
    state, _, _, home, _ = setup
    with (state['projection'] / 'projected.jsonl').open('a', encoding='utf-8') as stream:
        stream.write('\n' + json.dumps(dict(ref=REF, revision='additional-local-revision', status='committed', written={'edges': 0})))
    monkeypatch.setattr(exchange, '_admin', lambda *_args, **_kwargs: pytest.fail('admin must not run'))
    with pytest.raises(ValueError, match='local committed'):
        exchange.restore_snapshot(out, **state, neo4j_home=home, consumer_receipt=tmp_path / 'preflight.json', rollback=tmp_path / 'rollback', bolt_port=7688, apply=True)


def test_embedding_mismatch_blocks_before_admin(tmp_path, setup):
    out = exported(tmp_path, setup)
    state, _, _, home, _ = setup
    profile = exchange.read_json(state['ingestion'] / 'embedding-profile.json')
    profile['embedding'] = 'another-vector-space'
    json_file(state['ingestion'] / 'embedding-profile.json', profile)
    with pytest.raises(ValueError, match='embedding space'):
        exchange.restore_snapshot(out, **state, neo4j_home=home, consumer_receipt=tmp_path / 'preflight.json', rollback=tmp_path / 'rollback', bolt_port=7688)


def test_wrong_home_port_blocks(tmp_path, setup):
    out = exported(tmp_path, setup)
    state, _, _, home, _ = setup
    (home / 'conf/neo4j.conf').write_text('server.bolt.listen_address=127.0.0.1:7699\n', encoding='utf-8')
    with pytest.raises(ValueError, match='home Bolt target differs'):
        exchange.restore_snapshot(out, **state, neo4j_home=home, consumer_receipt=tmp_path / 'preflight.json', rollback=tmp_path / 'rollback', bolt_port=7688)


def test_native_home_allows_repeated_jvm_arguments(setup):
    _, _, _, home, _ = setup
    with (home / 'conf/neo4j.conf').open('a', encoding='utf-8') as stream:
        stream.write('server.jvm.additional=-XX:+UseG1GC\nserver.jvm.additional=-XX:+AlwaysPreTouch\n')
    exchange.require_home_target(home, 7688)


def test_live_port_blocks(monkeypatch):
    # Shipped contract tests run with network access forbidden, including binds.
    # Real native lifecycle/readback is verified separately on isolated Neo4j.
    from types import SimpleNamespace
    closed = []
    monkeypatch.setattr(socket, 'create_connection', lambda *args, **kwargs:
                        SimpleNamespace(close=lambda: closed.append(True)))
    with pytest.raises(ValueError, match='Bolt is listening'):
        exchange.require_offline(7688)
    assert closed == [True]


def test_dry_run_preserves_state(tmp_path, setup):
    out = exported(tmp_path, setup)
    state, _, _, home, _ = setup
    before = {name: exchange.files(path) for name, path in state.items()}
    result = exchange.restore_snapshot(out, **state, neo4j_home=home, consumer_receipt=tmp_path / 'preflight.json', rollback=tmp_path / 'rollback', bolt_port=7688)
    assert result['status'] == 'review_only'
    assert not (tmp_path / 'rollback').exists()
    assert before == {name: exchange.files(path) for name, path in state.items()}


def test_failed_load_restores_exact_prior_state(tmp_path, setup, monkeypatch):
    out = exported(tmp_path, setup)
    state, _, _, home, _ = setup
    (state['registry'] / 'consumer-only.txt').write_text('consumer state', encoding='utf-8')
    exchange.preflight_consumer(out, **state, neo4j_home=home, receipt=tmp_path / 'preflight.json', writers_held=True)
    before = {name: exchange.files(path) for name, path in state.items()}
    commands = []

    def admin(_home, args, *, log, neo4j_conf=None):
        commands.append(args)
        if args[1] == 'dump':
            target = Path(next(arg.partition('=')[2] for arg in args if arg.startswith('--to-path=')))
            (target / 'neo4j.dump').write_bytes(b'rollback-native-placeholder')
        elif len(commands) == 2:
            (state['registry'] / 'consumer-only.txt').unlink()
            raise ValueError('injected native load failure')

    monkeypatch.setattr(exchange, '_admin', admin)
    with pytest.raises(ValueError, match='injected native load failure'):
        exchange.restore_snapshot(out, **state, neo4j_home=home, consumer_receipt=tmp_path / 'preflight.json', rollback=tmp_path / 'rollback', bolt_port=7688, apply=True)
    assert [row[1] for row in commands] == ['dump', 'load', 'load']
    assert before == {name: exchange.files(path) for name, path in state.items()}


def test_readback_requires_complete_graph_parity(tmp_path, setup, monkeypatch):
    out = exported(tmp_path, setup)
    state, *_, witness = setup
    assert exchange.readback_snapshot(out, ingestion=state['ingestion'])['status'] == 'native_graph_readback_verified'
    monkeypatch.setattr(exchange, 'graph_witness', lambda *_: dict(witness, sha256='changed'))
    with pytest.raises(ValueError, match='consumer graph differs'):
        exchange.readback_snapshot(out, ingestion=state['ingestion'])


def test_missing_online_preflight_blocks_offline_restore(tmp_path, setup):
    out = exported(tmp_path, setup)
    state, _, _, home, _ = setup
    receipt = tmp_path / 'preflight.json'
    value = exchange.read_json(receipt)
    value['graph']['groups'] = []
    json_file(receipt, value)
    with pytest.raises(ValueError, match='preflight receipt'):
        exchange.restore_snapshot(out, **state, neo4j_home=home, consumer_receipt=receipt,
                                  rollback=tmp_path / 'rollback', bolt_port=7688)


def test_source_ungrouped_nodes_are_refused(monkeypatch):
    from neo4j import GraphDatabase

    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def run(self, _query):
            return self

        def data(self):
            return [{'group': GROUP}, {'group': None}]

        def execute_read(self, *_):
            pytest.fail('group export must not run when ungrouped nodes are present')

    class Driver(Session):
        def session(self, **_):
            return Session()

    monkeypatch.setattr(GraphDatabase, 'driver', lambda *_args, **_kwargs: Driver())
    with pytest.raises(ValueError, match='ungrouped'):
        exchange.graph_witness(dict(uri='bolt://127.0.0.1:7688', database='neo4j'), GROUP)


def test_attempt_written_counts_do_not_override_planned_inventory(tmp_path, setup):
    state, *_args, witness = setup
    path = state['projection'] / 'projected.jsonl'
    rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
    rows[-1]['written']['edges'] = 0
    path.write_text('\n'.join(json.dumps(row) for row in rows), encoding='utf-8')
    exchange.corroborate_projection(path, witness)


def test_zero_record_revision_needs_its_native_episode(tmp_path, setup):
    state, *_args, witness = setup
    path = state['projection'] / 'projected.jsonl'
    rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
    rows[0]['ids']['edges'] = 0
    path.write_text('\n'.join(json.dumps(row) for row in rows), encoding='utf-8')
    witness['committed_revisions'] = []
    witness['episode_sources'] = []
    with pytest.raises(ValueError, match='not corroborated'):
        exchange.corroborate_projection(path, witness)


def test_unchanged_side_group_can_roll_forward_from_verified_baseline(tmp_path, setup):
    state, *_ = setup
    profile = exchange.read_json(state['ingestion'] / 'embedding-profile.json')
    old, new = {'sha256': 'old-side-group'}, {'sha256': 'new-canonical-side-group'}
    local = {'database_groups': {GROUP: {}, 'side': old}}
    incoming = {'database_groups': {GROUP: {}, 'side': new}}
    with pytest.raises(ValueError, match='non-primary'):
        exchange.protect_side_groups(profile, state['ingestion'], GROUP, local, incoming)
    json_file(state['ingestion'] / 'snapshot-baseline.json',
              dict(format=exchange.FORMAT + '-baseline', profile=profile, snapshot_sha256='a' * 64,
                   database_groups={GROUP: {}, 'side': old}))
    exchange.protect_side_groups(profile, state['ingestion'], GROUP, local, incoming)


def test_locally_changed_or_extra_side_groups_block_refresh(tmp_path, setup):
    state, *_ = setup
    profile = exchange.read_json(state['ingestion'] / 'embedding-profile.json')
    json_file(state['ingestion'] / 'snapshot-baseline.json',
              dict(format=exchange.FORMAT + '-baseline', profile=profile, snapshot_sha256='a' * 64,
                   database_groups={GROUP: {}, 'side': {'sha256': 'baseline'}}))
    local = {'database_groups': {GROUP: {}, 'side': {'sha256': 'locally-changed'}}}
    incoming = {'database_groups': {GROUP: {}, 'side': {'sha256': 'canonical'}}}
    with pytest.raises(ValueError, match='non-primary'):
        exchange.protect_side_groups(profile, state['ingestion'], GROUP, local, incoming)
    local['database_groups']['side'] = {'sha256': 'baseline'}
    incoming['database_groups'].pop('side')
    with pytest.raises(ValueError, match='non-primary'):
        exchange.protect_side_groups(profile, state['ingestion'], GROUP, local, incoming)


def test_side_group_exact_incoming_match_needs_no_baseline(tmp_path, setup):
    state, *_ = setup
    profile = exchange.read_json(state['ingestion'] / 'embedding-profile.json')
    local = {'database_groups': {GROUP: {}, 'side': {'sha256': 'same'}}}
    exchange.protect_side_groups(profile, state['ingestion'], GROUP, local, local)


def test_readback_saves_local_all_group_baseline(tmp_path, setup):
    out = exported(tmp_path, setup)
    state, *_args, witness = setup
    exchange.readback_snapshot(out, ingestion=state['ingestion'])
    baseline = exchange.read_json(state['ingestion'] / 'snapshot-baseline.json')
    assert baseline['snapshot_sha256'] == exchange.sha(out / 'snapshot.json')
    assert baseline['database_groups'] == witness['database_groups']
    assert baseline['profile'] == exchange.read_json(state['ingestion'] / 'embedding-profile.json')


def test_export_does_not_transfer_source_machines_install_baseline(tmp_path, setup):
    state, *_args, witness = setup
    json_file(state['ingestion'] / 'snapshot-baseline.json', {'machine_local': True})
    # Export preserves source baseline locally but does not copy it into portable state.
    state, native, capture, *_ = setup
    out = tmp_path / 'snapshot'
    exchange.export_snapshot(native, capture, **state, group=GROUP, out=out, writers_held=True)
    assert (state['ingestion'] / 'snapshot-baseline.json').is_file()
    assert not (out / 'state/ingestion/snapshot-baseline.json').exists()


def test_locally_deleted_baseline_side_group_blocks_resurrection(tmp_path, setup):
    state, *_ = setup
    profile = exchange.read_json(state['ingestion'] / 'embedding-profile.json')
    json_file(state['ingestion'] / 'snapshot-baseline.json',
              dict(format=exchange.FORMAT + '-baseline', profile=profile, snapshot_sha256='a' * 64,
                   database_groups={GROUP: {}, 'side': {'sha256': 'baseline'}}))
    local = {'database_groups': {GROUP: {}}}
    incoming = {'database_groups': {GROUP: {}, 'side': {'sha256': 'canonical'}}}
    with pytest.raises(ValueError, match='locally deleted'):
        exchange.protect_side_groups(profile, state['ingestion'], GROUP, local, incoming)


def test_external_managed_config_is_bound_to_preflight_and_restore(tmp_path, setup):
    out = exported(tmp_path, setup)
    state, _, _, home, _ = setup
    managed_conf = tmp_path / 'managed/database/conf'
    managed_conf.mkdir(parents=True)
    (managed_conf / 'neo4j.conf').write_text('server.bolt.listen_address=127.0.0.1:7688\n', encoding='utf-8')
    (home / 'conf/neo4j.conf').write_text('server.bolt.listen_address=127.0.0.1:7699\n', encoding='utf-8')
    receipt = tmp_path / 'managed-preflight.json'
    result = exchange.preflight_consumer(out, **state, neo4j_home=home, neo4j_conf=managed_conf,
                                         receipt=receipt, writers_held=True)
    assert result['neo4j_conf'] == str(managed_conf.resolve())
    restored = exchange.restore_snapshot(out, **state, neo4j_home=home, neo4j_conf=managed_conf,
                                         consumer_receipt=receipt, rollback=tmp_path / 'rollback', bolt_port=7688)
    assert restored['status'] == 'review_only'
    with pytest.raises(ValueError, match='preflight receipt'):
        exchange.restore_snapshot(out, **state, neo4j_home=home, consumer_receipt=receipt,
                                  rollback=tmp_path / 'rollback', bolt_port=7688)


def test_native_admin_uses_explicit_managed_conf(tmp_path, setup, monkeypatch):
    from types import SimpleNamespace
    _, _, _, home, _ = setup
    managed_conf = tmp_path / 'managed/conf'
    managed_conf.mkdir(parents=True)
    binary = home / 'bin' / ('neo4j-admin.bat' if exchange.os.name == 'nt' else 'neo4j-admin')
    binary.parent.mkdir()
    binary.write_text('unit-only native admin placeholder', encoding='utf-8')
    observed = {}

    def run(_args, **kwargs):
        observed['conf'] = kwargs['env']['NEO4J_CONF']
        observed['home'] = kwargs['env']['NEO4J_HOME']
        return SimpleNamespace(returncode=0, stdout='', stderr='')

    monkeypatch.setattr(exchange.subprocess, 'run', run)
    exchange._admin(home, ['database', 'dump', 'neo4j'], log=tmp_path / 'private.log', neo4j_conf=managed_conf)
    assert observed == {'conf': str(managed_conf.resolve()), 'home': str(home.resolve())}
