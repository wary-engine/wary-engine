"""Recurring policy, durable budget and frozen-inventory boundaries; no model or graph calls."""
from datetime import datetime, timedelta
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from wary.intake import owner, personal_sources, recurring, recurring_sources


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    from wary.graph import records
    from wary.intake import scrub

    monkeypatch.setenv('WARY_NO_DOTENV', '1')
    monkeypatch.delenv('WARY_SCRUB_PATH', raising=False)
    monkeypatch.delenv('WARY_SCRUB_PATTERNS', raising=False)
    monkeypatch.delenv('WARY_ALLOW_NO_SCREEN_RULES', raising=False)
    monkeypatch.setattr(owner, 'ROOT', tmp_path)
    monkeypatch.setattr(records, 'ROOT', tmp_path)
    monkeypatch.setattr(records, 'DESTINATIONS', tmp_path / 'data/state/destinations.json')
    (tmp_path / 'data/state').mkdir(parents=True)
    screen_file = tmp_path / 'data/screen.txt'
    screen_file.write_text('pattern: (?i)MATTER-[0-9]{4}\n', encoding='utf-8')
    monkeypatch.setattr(scrub, 'SCREEN_PATH', screen_file)
    monkeypatch.setattr(owner, 'owner_name', lambda: 'User')
    monkeypatch.setattr(owner, 'role_routes', lambda *args, **kwargs: [])
    monkeypatch.setattr(owner, 'neo4j_settings', lambda: dict(uri='bolt://127.0.0.1:7687', database='neo4j'))
    monkeypatch.setattr(personal_sources, 'MANIFEST', tmp_path / 'data/state/personal-sources.json')
    return tmp_path


def configuration(root):
    return dict(version=1, sources=[dict(kind='codex', path=str(root))], browser_sites=[],
                profile='local', provider=None, route=dict(provider='local'), group='wary-dev-recurring',
                neo4j_uri='bolt://127.0.0.1:7687', neo4j_database='neo4j', registry=str(root / 'identity'),
                approved_by='User', approved_at=datetime.now().astimezone().isoformat(),
                dollars=1., calls=10, authorization='Approved recurring source folders and daily allowance')


def reservation(ledger, *, dollars=0., calls=0, limits=None, status='settled'):
    recurring._write(ledger.with_suffix('.jsonl.reservations.json'),
        dict(version=1, ledger=str(ledger.resolve()), baseline=dict(dollars=0., calls=0),
             limits=limits or dict(dollars=1., calls=10),
             reservations={str(n): dict(dollars=dollars / calls, counts_call=1, status=status)
                           for n in range(calls)}))


def test_preview_writes_no_configuration_and_requires_approval(isolated, capsys):
    args = ['configure', '--source', 'codex=' + str(isolated), '--group', 'wary-dev-recurring', '--profile', 'local', '--dollars', '0', '--calls', '10']
    assert recurring.main(args) == 0
    assert not recurring.config_path().exists()
    assert json.loads(capsys.readouterr().out)['status'] == 'preview'
    assert recurring.main([*args, '--approve']) == 0
    assert recurring._read(recurring.config_path())['approved_by'] == 'User'
    assert recurring._read(recurring.config_path())['screen_policy'] == 'rules_active'


def test_schedule_refuses_before_export_when_screen_unconfigured_and_honors_explicit_zero_rule_opt_in(isolated, monkeypatch, capsys):
    from wary.intake import scrub

    screen_file = isolated / 'data/screen.txt'
    screen_file.write_text('# comments only\n', encoding='utf-8')

    # 1. configure --approve refuses when screening is unconfigured.
    args = ['configure', '--source', 'codex=' + str(isolated), '--group', 'wary-dev-recurring', '--profile', 'local', '--dollars', '0', '--calls', '10']
    assert recurring.main([*args, '--approve']) == 1
    assert not recurring.config_path().exists()
    capsys.readouterr()

    # 2. run() and browser-pull refuse BEFORE calling _export() when screening is unconfigured.
    recurring._write(recurring.config_path(), configuration(isolated))
    monkeypatch.setattr(recurring, '_export', lambda *a, **k: pytest.fail('browser export must not run before screen check'))
    with pytest.raises(scrub.ScreenConfigurationError):
        recurring.run(dry=True)
    with pytest.raises(scrub.ScreenConfigurationError):
        recurring.run(dry=False)
    assert recurring.main(['browser-pull']) == 1
    capsys.readouterr()

    # 3. A legacy/rules-approved schedule cannot silently degrade to policy: no-confidential-rules without re-approval.
    screen_file.write_text('policy: no-confidential-rules\n', encoding='utf-8')
    with pytest.raises(scrub.ScreenConfigurationError):
        recurring.run(dry=False)

    # 4. Re-approving with policy: no-confidential-rules records owner_confirmed_empty and passes preview + capture.
    assert recurring.main([*args, '--approve']) == 0
    saved = recurring._read(recurring.config_path())
    assert saved['screen_policy'] == 'owner_confirmed_empty'
    capsys.readouterr()
    preview, rc = recurring.run(dry=True)
    assert (preview['status'], rc, preview['screen_policy']) == ('preview', 0, 'owner_confirmed_empty')
    cap = recurring_sources.capture_sources(
        [dict(kind='codex', path=str(isolated))],
        isolated / 'zero-cap',
        approved_by='User',
        approved_at=saved['approved_at'],
        allow_empty_screen=True,
    )
    assert cap['screen_policy'] == 'owner_confirmed_empty'
    assert not cap['errors']


@pytest.mark.parametrize('change', [dict(dollars=-1), dict(dollars=float('nan')), dict(calls=0),
                                    dict(approved_by='Another owner'), dict(approved_at='')])
def test_invalid_approval_or_limits_refused(isolated, change):
    config = dict(configuration(isolated), **change)
    with pytest.raises(ValueError):
        recurring._validate(config)


def test_dry_run_never_discovers_or_exports(isolated, monkeypatch):
    recurring._write(recurring.config_path(), configuration(isolated))
    monkeypatch.setattr(recurring_sources, 'capture_sources', lambda *a, **k: pytest.fail('discovery'))
    monkeypatch.setattr(recurring, '_export', lambda *a: pytest.fail('browser export'))
    result, code = recurring.run(dry=True)
    assert (result['status'], code) == ('preview', 0)
    assert not (isolated / 'data/runs').exists()


def test_hold_prevents_discovery_before_configuration(isolated, monkeypatch):
    from wary.intake import holds
    monkeypatch.setattr(holds, 'check_gate', lambda *a, **k: dict(allowed=False, reason='Owner hold'))
    result, code = recurring.run()
    assert (result['status'], code) == ('held', 3)


def test_large_native_ref_inventory_uses_file_not_windows_argv(isolated):
    refs = ['codex:' + ('a' * 140) + str(n) for n in range(10000)]
    command = recurring._ingest_command(configuration(isolated), isolated / 'run', refs, dry=False)
    assert '--refs-file' in command
    assert '--ref' not in command
    assert len(' '.join(command)) < 3000


def test_day_allowance_is_shared_across_completed_inventories(isolated):
    config = configuration(isolated)
    first, second = isolated / 'first', isolated / 'second'
    assert recurring._daily_limits(config, first) == dict(dollars=1., calls=10)
    reservation(first / 'ingest/budget.jsonl', dollars=.7, calls=7)
    assert recurring._daily_limits(config, second) == dict(dollars=.3, calls=3)
    reservation(second / 'ingest/budget.jsonl', dollars=.3, calls=3, limits=dict(dollars=.3, calls=3))
    assert recurring._daily_limits(config, second) is None


def test_next_day_resumes_with_fresh_allowance_without_deleting_charges(isolated):
    config = configuration(isolated)
    run = isolated / 'run'
    ledger = run / 'ingest/budget.jsonl'
    recurring._daily_limits(config, run)
    reservation(ledger, dollars=1., calls=10)
    assert recurring._daily_limits(config, run) is None
    tomorrow = datetime.now().astimezone() + timedelta(days=1)
    with patch.object(recurring, 'datetime') as clock:
        clock.now.return_value = tomorrow
        assert recurring._daily_limits(config, run) == dict(dollars=2., calls=20)
    state = recurring._read(ledger.with_suffix('.jsonl.reservations.json'))
    assert len(state['reservations']) == 10
    assert state['limits'] == dict(dollars=2., calls=20)
    assert len(state['reconciliations']) == 1


def test_uncertain_requests_keep_their_ceiling_and_open_requests_prevent_raise(isolated):
    config = configuration(isolated)
    run = isolated / 'run'
    ledger = run / 'ingest/budget.jsonl'
    reservation(ledger, dollars=1., calls=10, status='reserved')
    with pytest.raises(ValueError, match='reservation'):
        recurring._daily_limits(config, run)
    state = recurring._read(ledger.with_suffix('.jsonl.reservations.json'))
    assert state['limits'] == dict(dollars=1., calls=10)
    assert not (recurring.state_dir() / 'recurring-allowances').exists()


def test_pending_inventory_does_not_rediscover_and_rejects_changed_configuration(isolated, monkeypatch):
    config = configuration(isolated)
    recurring._write(recurring.config_path(), config)
    recurring._write(recurring.state_dir() / 'recurring-pending.json', dict(configuration_sha256='previous', run_dir='unused'))
    monkeypatch.setattr(recurring_sources, 'capture_sources', lambda *a, **k: pytest.fail('rediscovery'))
    with pytest.raises(ValueError, match='previous configuration'):
        recurring.run()


def test_owner_withdrawal_blocks_frozen_inventory_before_model_call(isolated, monkeypatch):
    config = configuration(isolated)
    run = isolated / 'run'
    source = run / 'source'
    source.parent.mkdir()
    source.write_bytes(b'original source pin')
    recurring._write(recurring.config_path(), config)
    recurring._write(recurring.state_dir() / 'recurring-pending.json',
                     dict(configuration_sha256=recurring._digest(config), run_dir=str(run)))
    recurring._write(run / 'inventory.json', dict(refs=['codex:source'], sources=[
        dict(ref='codex:source', snapshot_path=str(source), sha256=recurring.hashlib.sha256(source.read_bytes()).hexdigest())]))
    recurring._write(personal_sources.MANIFEST, dict(version=1, sources=[]))
    monkeypatch.setattr(personal_sources, '_entries', lambda *a: [dict(ref='codex:source', withdrawn_at='owner decision')])
    monkeypatch.setattr(recurring.subprocess, 'run', lambda *a, **k: pytest.fail('model child'))
    with pytest.raises(ValueError, match='admission changed'):
        recurring.run()


def test_export_failure_is_nonzero_even_if_local_discovery_succeeds(isolated, monkeypatch):
    recurring._write(recurring.config_path(), configuration(isolated))
    monkeypatch.setattr(recurring, '_export', lambda *a: [dict(site='chatgpt', exit_code=3)])
    monkeypatch.setattr(recurring_sources, 'capture_sources', lambda *a, **k: dict(refs=[], sources=[], errors=[], excluded=[]))
    result, code = recurring.run()
    assert (result['status'], code) == ('incomplete', 2)
    assert not (recurring.state_dir() / 'recurring-pending.json').exists()
    assert recurring._read(recurring.state_dir() / 'recurring-latest.json')['exports'][0]['exit_code'] == 3


def test_private_and_normal_exports_have_distinct_contexts_and_checkpoints(isolated, monkeypatch):
    config = dict(configuration(isolated), browser_sites=['chatgpt'], private_browser_sites=['chatgpt'],
                  exporter=str(isolated / 'tools/cli.py'))
    commands = []
    def run(command, **kwargs):
        commands.append(command)
        return type('Result', (), {'returncode': 3 if '--incognito' in command else 0})()
    monkeypatch.setattr(recurring.subprocess, 'run', run)
    directory = isolated / 'capture'
    directory.mkdir()
    normal, private = recurring._export(config, directory)
    assert normal['private'] is False and private['private'] is True
    assert '--incognito' not in commands[0] and '--incognito' in commands[1]
    for flag in ('--dest', '--state-file', '--inventory'):
        assert commands[0][commands[0].index(flag) + 1] != commands[1][commands[1].index(flag) + 1]
    assert 'action_required' in private
    assert len(commands) == 2  # missing access is surfaced, never retried in a loop


@pytest.mark.parametrize('payload', [[], {}, [1], [''], ['codex:valid', None]])
def test_invalid_refs_file_is_refused_before_model_start(isolated, payload):
    from wary.extract import ingest
    path = isolated / 'refs.json'
    recurring._write(path, payload)
    with pytest.raises(SystemExit) as stopped:
        ingest.main(['--selection', 'personal', '--run', str(isolated / 'ingest'),
                     '--group', 'wary-dev-recurring', '--refs-file', str(path), '--dry-run'])
    assert stopped.value.code == 2


def test_daily_deadline_refuses_new_request_reservations_before_dispatch(isolated, monkeypatch):
    from wary.extract import concurrent_budget
    monkeypatch.setenv('WARY_CONCURRENT_BUDGET', '1')
    monkeypatch.setenv('WARY_LEDGER', str(isolated / 'deadline/budget.jsonl'))
    monkeypatch.setenv('WARY_BUDGET_DOLLARS', '0')
    monkeypatch.setenv('WARY_BUDGET_CALLS', '10')
    monkeypatch.setenv('WARY_BUDGET_UNTIL', (datetime.now().astimezone() - timedelta(seconds=1)).isoformat())
    with pytest.raises(SystemExit, match='allowance date ended'):
        concurrent_budget.reserve(0, {})
    assert not (isolated / 'deadline/budget.jsonl.reservations.json').exists()


def test_zero_source_quiet_night_omits_missing_ingest_dir_and_completes(isolated, monkeypatch):
    from datetime import timezone
    from types import SimpleNamespace
    config = dict(configuration(isolated), version=2,
                  follow_on_authorization='fresh-backup-and-eight-guarded-reconciliation-packets')
    recurring._write(recurring.config_path(), config)
    monkeypatch.setattr(recurring_sources, 'capture_sources',
                        lambda *a, **k: dict(refs=[], sources=[], errors=[], excluded=[]))
    calls = []
    def fake_run(command, **kwargs):
        calls.append(command)
        if 'wary.graph.backup' in command:
            assert '--run' not in command
            dest = Path(command[command.index('backup') + 2])
            dest.mkdir(parents=True, exist_ok=True)
            recurring._write(dest / 'manifest.json', dict(
                group=config['group'],
                neo4j=dict(uri=config['neo4j_uri'], database=config['neo4j_database']),
                registry=config['registry'],
                created_at=datetime.now(timezone.utc).isoformat(),
            ))
            return SimpleNamespace(returncode=0)
        result_path = Path(command[command.index('--result') + 1])
        recurring._write(result_path, dict(
            status='complete', group=config['group'], database=config['neo4j_database'],
            target_id=owner.neo4j_target_id(dict(uri=config['neo4j_uri'], database=config['neo4j_database'])),
            counts=dict(staged_operations=0, transient_gpu_busy_deferred=0),
        ))
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(recurring.subprocess, 'run', fake_run)
    result, code = recurring.run()
    assert (result['status'], code) == ('complete', 0)
    assert len(calls) == 2
    assert not (recurring.state_dir() / 'recurring-pending.json').exists()


def test_missing_prior_backup_manifest_triggers_fresh_backup(isolated, monkeypatch):
    from datetime import timezone
    from types import SimpleNamespace
    config = dict(configuration(isolated), version=2,
                  follow_on_authorization='fresh-backup-and-eight-guarded-reconciliation-packets')
    directory = isolated / 'run'
    directory.mkdir()
    missing_dir = directory / 'backup-1'
    recurring._write(directory / 'follow-on.json', dict(status='pending', stages=dict(
        backup=dict(status='complete', path=str(missing_dir), attempts=[dict(status='complete', exit_code=0)]),
        reconciliation=dict(status='incomplete', attempts=[dict(status='incomplete', exit_code=1)]),
    )))
    calls = []
    def fake_run(command, **kwargs):
        calls.append(command)
        if 'wary.graph.backup' in command:
            dest = Path(command[command.index('backup') + 2])
            dest.mkdir(parents=True, exist_ok=True)
            recurring._write(dest / 'manifest.json', dict(
                group=config['group'],
                neo4j=dict(uri=config['neo4j_uri'], database=config['neo4j_database']),
                registry=config['registry'],
                created_at=datetime.now(timezone.utc).isoformat(),
            ))
            return SimpleNamespace(returncode=0)
        result_path = Path(command[command.index('--result') + 1])
        recurring._write(result_path, dict(
            status='complete', group=config['group'], database=config['neo4j_database'],
            target_id=owner.neo4j_target_id(dict(uri=config['neo4j_uri'], database=config['neo4j_database'])),
            counts=dict(staged_operations=0, transient_gpu_busy_deferred=0),
        ))
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(recurring.subprocess, 'run', fake_run)
    state = recurring._follow_on(config, directory)
    assert state['status'] == 'complete'
    assert sum('wary.graph.backup' in cmd for cmd in calls) == 1
    assert Path(state['stages']['backup']['path']) != missing_dir


def test_overnight_run_skips_closed_private_browser_pull_while_keeping_note(isolated, monkeypatch):
    exporter = isolated / 'tools/cli.py'
    exporter.parent.mkdir(parents=True)
    exporter.write_text('# exporter\n', encoding='utf-8')
    config = dict(configuration(isolated), version=2,
                  browser_sites=['chatgpt'], private_browser_sites=['claude'],
                  exporter=str(exporter),
                  follow_on_authorization='fresh-backup-and-eight-guarded-reconciliation-packets')
    recurring._write(recurring.config_path(), config)
    seen_configs = []
    def fake_export(cfg, directory):
        seen_configs.append(cfg)
        return [dict(site='chatgpt', private=False, exit_code=0)]
    monkeypatch.setattr(recurring, '_export', fake_export)
    monkeypatch.setattr(recurring_sources, 'capture_sources',
                        lambda *a, **k: dict(refs=[], sources=[], errors=[], excluded=[]))
    monkeypatch.setattr(recurring, '_follow_on', lambda *a: dict(status='complete', stages={}))
    result, code = recurring.run()
    assert (result['status'], code) == ('complete', 0)
    assert seen_configs[0]['browser_sites'] == ['chatgpt']
    assert seen_configs[0]['private_browser_sites'] == []
    assert 'browser-pull' in result.get('private_browser_note', '')


def test_committed_refs_run_follow_on_when_export_fails_and_keep_pending_until_complete(isolated, monkeypatch):
    from types import SimpleNamespace
    config = dict(configuration(isolated), version=2,
                  follow_on_authorization='fresh-backup-and-eight-guarded-reconciliation-packets')
    recurring._write(recurring.config_path(), config)
    src_file = isolated / 'chat.jsonl'
    src_file.write_bytes(b'hello')
    digest = recurring.hashlib.sha256(src_file.read_bytes()).hexdigest()
    recurring._write(personal_sources.MANIFEST, dict(version=1, sources=[]))
    monkeypatch.setattr(personal_sources, '_entries', lambda *a: [
        dict(ref='codex:chat', path=str(src_file), sha256=digest)
    ])
    monkeypatch.setattr(recurring, '_export', lambda *a: [dict(site='chatgpt', exit_code=3)])
    monkeypatch.setattr(recurring_sources, 'capture_sources', lambda *a, **k: dict(
        refs=['codex:chat'],
        sources=[dict(ref='codex:chat', snapshot_path=str(src_file), sha256=digest)],
        errors=[], excluded=[],
    ))
    monkeypatch.setattr(recurring.subprocess, 'run', lambda *a, **k: SimpleNamespace(returncode=0))
    follow_calls = []
    def pending_follow_on(cfg, directory):
        follow_calls.append(directory)
        return dict(status='pending', reason='daily_allowance_exhausted')
    monkeypatch.setattr(recurring, '_follow_on', pending_follow_on)
    result, code = recurring.run()
    assert (result['status'], code) == ('incomplete', 2)
    assert len(follow_calls) == 1
    assert (recurring.state_dir() / 'recurring-pending.json').exists()
    monkeypatch.setattr(recurring, '_follow_on', lambda cfg, directory: dict(status='complete', stages={}))
    result2, code2 = recurring.run()
    assert (result2['status'], code2) == ('incomplete', 2)
    assert not (recurring.state_dir() / 'recurring-pending.json').exists()
