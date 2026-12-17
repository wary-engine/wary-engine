"""Coverage contracts using a deterministic fictional native chat, without host data."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path

import pytest

from wary.intake import coverage, owner, personal_sources as personal, recurring, recurring_sources, scrub


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(owner, 'ROOT', tmp_path)
    monkeypatch.setattr(personal, 'MANIFEST', tmp_path / 'data/state/personal-sources.json')
    monkeypatch.setenv('WARY_NO_DOTENV', '1')
    return tmp_path


@pytest.fixture(scope='module')
def native(tmp_path_factory):
    path = tmp_path_factory.mktemp('native-source') / 'rollout-2026-01-02T10-00-00-a3333333-3333-4333-8333-333333333333.jsonl'
    rows = [dict(type='session_meta', timestamp='2026-01-02T10:00:00Z',
                 payload=dict(id='a3333333-3333-4333-8333-333333333333', source='cli'))]
    for index, (role, text) in enumerate([
        ('user', 'For the fictional Cedar Lantern project, use SQLite for the offline catalogue.'),
        ('assistant', 'The offline catalogue will use SQLite.'),
    ], 1):
        rows.append(dict(type='response_item', timestamp=f'2026-01-02T10:0{index}:00Z',
                         payload=dict(type='message', id=f'coverage-message-{index}', role=role,
                                      content=[dict(type='input_text' if role == 'user' else 'output_text', text=text)])))
    raw = ''.join(json.dumps(row) + '\n' for row in rows).encode('utf-8')
    path.write_bytes(raw)
    return path, raw


@pytest.fixture
def captured(isolated, native, monkeypatch):
    path, raw = native
    target = isolated / 'native' / path.name
    target.parent.mkdir(parents=True)
    target.write_bytes(raw)
    screen = isolated / 'screen.txt'
    screen.write_text('pattern: UNMATCHED_COVERAGE_TEST_SENTINEL\n')
    monkeypatch.setattr(scrub, 'SCREEN_PATH', screen)
    scopes = [dict(kind='codex', path=str(isolated / 'native'))]
    result = recurring_sources.capture_sources(scopes, isolated / 'run', approved_by=owner.owner_name(),
                                              approved_at=datetime.now(timezone.utc).isoformat())
    assert not result['errors'] and result['sources']
    report = coverage.audit(scopes=scopes, group='wary-dev-coverage')
    row = report['sources'][0]
    receipt = dict(ref=row['ref'], status='committed', source_sha256=row['source_sha256'],
                   dialogue_sha256=row['dialogue_sha256'], revision='a' * 64,
                   identity_completion=dict(assignment=dict(records=[])), at=datetime.now(timezone.utc).isoformat())
    ledger = isolated / 'data/state/record-projection/wary-dev-coverage/projected.jsonl'
    ledger.parent.mkdir(parents=True)
    ledger.write_text(json.dumps(receipt) + '\n')
    (ledger.parent / 'neo4j-target.json').write_text(json.dumps(dict(target_id=owner.neo4j_target_id())))
    return scopes, target, ledger, receipt


def test_no_configuration_is_not_success_and_writes_nothing(isolated):
    before = set(isolated.rglob('*'))
    report = coverage.audit()
    assert report['status'] == 'attention_required'
    assert report['issues'][0]['category'] == 'no_source_scopes'
    assert set(isolated.rglob('*')) == before


def test_missing_root_is_explicit_not_empty_success(isolated):
    report = coverage.audit(scopes=[dict(kind='codex', path=str(isolated / 'absent'))])
    assert report['scopes'][0]['status'] == 'unavailable'
    assert report['status'] == 'attention_required'


def test_recorded_zero_claim_receipt_is_not_missing_chat(captured):
    scopes, target, ledger, receipt = captured
    report = coverage.audit(scopes=scopes, group='wary-dev-coverage')
    row = report['sources'][0]
    assert row['capture'] == 'current' and row['ingestion'] == 'recorded'
    assert row['local_graph']['status'] == row['canonical_merge']['status'] == 'not_checked'
    assert report['status'] == 'observed'
    assert not any('_native_path' in r or '_messages' in r for r in report['sources'])
    text = json.dumps(report)
    assert str(target) not in text and str(target.parent) not in text


def test_file_change_cannot_reuse_old_success(captured):
    scopes, target, ledger, receipt = captured
    target.write_bytes(target.read_bytes() + b'\n')
    row = coverage.audit(scopes=scopes, group='wary-dev-coverage')['sources'][0]
    assert row['capture'] == 'changed_since_capture'
    assert row['ingestion'] == 'older_or_different_revision'


def test_partial_jsonl_tail_remains_visible(captured):
    scopes, target, ledger, receipt = captured
    target.write_bytes(target.read_bytes() + b'\n{"')
    report = coverage.audit(scopes=scopes, group='wary-dev-coverage')
    assert report['status'] == 'attention_required'
    assert report['issues'][0]['category'] == 'source_unreadable_or_changing'


def test_newer_planned_revision_is_not_older_committed_success(captured):
    scopes, target, ledger, receipt = captured
    with ledger.open('a') as stream:
        stream.write(json.dumps(dict(receipt, status='planned', revision='b' * 64)) + '\n')
    row = coverage.audit(scopes=scopes, group='wary-dev-coverage')['sources'][0]
    assert row['ingestion'] == 'in_progress'


def test_torn_ledger_prevents_false_green(captured):
    scopes, target, ledger, receipt = captured
    with ledger.open('a') as stream:
        stream.write('{"ref":')
    report = coverage.audit(scopes=scopes, group='wary-dev-coverage')
    assert report['status'] == 'attention_required'
    assert report['sources'][0]['ingestion'] == 'unverifiable_ledger'


def test_missing_snapshot_cannot_be_current(captured):
    scopes, target, ledger, receipt = captured
    admission = json.loads(personal.MANIFEST.read_text())['sources'][0]
    Path(admission['path']).unlink()
    assert coverage.audit(scopes=scopes, group='wary-dev-coverage')['sources'][0]['capture'] == 'snapshot_unavailable'


def peer_report(scopes, path):
    report = coverage.audit(scopes=scopes, group='wary-dev-coverage', device='canonical')
    for row in report['sources']:
        row['local_graph'] = dict(status='verified', revision=row['accepted_revision'], target_id=report['target_id'])
    path.write_text(json.dumps(report))
    return report


def test_copied_canonical_evidence_is_point_in_time(captured, isolated):
    scopes, target, ledger, receipt = captured
    path = isolated / 'canonical.json'
    peer_report(scopes, path)
    report = coverage.audit(scopes=scopes, group='wary-dev-coverage', canonical_report=path)
    assert report['sources'][0]['canonical_merge']['status'] == 'verified_at_report_time'
    assert report['canonical_observation']['age_seconds'] >= 0
    assert report['canonical_observation']['report_sha256'] == hashlib.sha256(path.read_bytes()).hexdigest()


def test_competing_extraction_of_same_bytes_is_not_canonical_match(captured, isolated):
    scopes, target, ledger, receipt = captured
    path = isolated / 'canonical.json'
    peer = peer_report(scopes, path)
    peer['sources'][0]['accepted_revision'] = 'b' * 64
    peer['sources'][0]['local_graph']['revision'] = 'b' * 64
    path.write_text(json.dumps(peer))
    report = coverage.audit(scopes=scopes, group='wary-dev-coverage', canonical_report=path)
    assert report['status'] == 'attention_required'
    assert report['sources'][0]['canonical_merge']['status'] == 'not_verified_for_current_revision'


def test_canonical_receipt_without_graph_revision_cannot_pass(captured, isolated):
    scopes, target, ledger, receipt = captured
    path = isolated / 'canonical.json'
    peer = peer_report(scopes, path)
    peer['sources'][0]['local_graph'].pop('revision')
    path.write_text(json.dumps(peer))
    report = coverage.audit(scopes=scopes, group='wary-dev-coverage', canonical_report=path)
    assert report['status'] == 'attention_required'


def test_invalid_future_canonical_report_is_visible(isolated):
    path = isolated / 'canonical.json'
    path.write_text(json.dumps(dict(schema=coverage.SCHEMA, sources=[], observed_at=(datetime.now(timezone.utc)+timedelta(days=1)).isoformat())))
    assert coverage._canonical(path, issues := []) is None
    assert issues == [dict(category='canonical_report_invalid')]


def test_audit_cli_will_not_overwrite_any_file(isolated, capsys):
    target = isolated / 'keep.json'
    target.write_text('preserve')
    assert recurring.main(['audit', '--output', str(target)]) != 0
    assert target.read_text() == 'preserve'


def test_metadata_output_is_exclusive_and_exit_reports_attention(isolated, capsys):
    path = isolated / 'report.json'
    assert recurring.main(['audit', '--json', '--output', str(path)]) == 2
    assert json.loads(path.read_text())['schema'] == coverage.SCHEMA
    assert json.loads(capsys.readouterr().out)['status'] == 'attention_required'


def test_wrong_projection_target_cannot_pass(captured):
    scopes, target, ledger, receipt = captured
    (ledger.parent / 'neo4j-target.json').write_text(json.dumps(dict(target_id='different-target')))
    report = coverage.audit(scopes=scopes, group='wary-dev-coverage')
    assert report['status'] == 'attention_required'
    assert report['sources'][0]['ingestion'] == 'unverifiable_ledger'


def test_schedule_target_override_is_honored(captured, isolated):
    scopes, target, ledger, receipt = captured
    settings = dict(owner.neo4j_settings(), uri='bolt://127.0.0.1:17688', database='audit')
    config = isolated / 'data/state/recurring.json'
    config.write_text(json.dumps(dict(sources=scopes, group='wary-dev-coverage',
                                      neo4j_uri=settings['uri'], neo4j_database=settings['database'])))
    (ledger.parent / 'neo4j-target.json').write_text(json.dumps(dict(target_id=owner.neo4j_target_id(settings))))
    report = coverage.audit()
    assert report['sources'][0]['ingestion'] == 'recorded'
    assert report['target_id'] == owner.neo4j_target_id(settings)


def test_malformed_canonical_nested_evidence_is_actionable(captured, isolated):
    scopes, target, ledger, receipt = captured
    path = isolated / 'bad-peer.json'
    peer = peer_report(scopes, path)
    peer['sources'][0]['local_graph'] = 'verified'
    path.write_text(json.dumps(peer))
    report = coverage.audit(scopes=scopes, group='wary-dev-coverage', canonical_report=path)
    assert report['status'] == 'attention_required'
    assert any(i['category'] == 'canonical_report_invalid' for i in report['issues'])


def test_invalid_scope_is_not_traceback(isolated):
    report = coverage.audit(scopes=['not-a-scope'])
    assert report['status'] == 'attention_required'
    assert report['issues'] == [dict(scope=1, category='invalid_source_scope')]
