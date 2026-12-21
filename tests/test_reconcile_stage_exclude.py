"""Offline unit tests for --exclude-packets and --exclude-file on reconcile_pipeline.py stage."""
from __future__ import annotations

from argparse import Namespace
from contextlib import contextmanager
import copy
import hashlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from wary.graph import backup, fold, repair_common as rc
from wary.intake import owner
from wary.librarian import graph_evidence, reconcile_pipeline as pipeline
from wary.librarian.journal import Journal

GROUP = 'test-stage-exclude-group'
SCOPE = {'database': 'neo4j', 'group': GROUP, 'target_id': 'target-exclude-1'}

PKT_A = 'dup-widget-alpha-111111'
PKT_B = 'dup-widget-beta-222222'
PKT_C = 'dup-widget-gamma-333333'

NODE_A1 = '11111111-1111-4111-8111-111111111111'
NODE_A2 = '11111111-1111-4111-8111-111111111112'
NODE_B1 = '22222222-2222-4222-8222-222222222221'
NODE_B2 = '22222222-2222-4222-8222-222222222222'
NODE_C1 = '33333333-3333-4333-8333-333333333331'
NODE_C2 = '33333333-3333-4333-8333-333333333332'

EP_A1 = 'aaaa1111-1111-4111-8111-111111111111'
EP_A2 = 'aaaa2222-2222-4222-8222-222222222222'
EP_B1 = 'bbbb1111-1111-4111-8111-111111111111'
EP_B2 = 'bbbb2222-2222-4222-8222-222222222222'
EP_C1 = 'cccc1111-1111-4111-8111-111111111111'
EP_C2 = 'cccc2222-2222-4222-8222-222222222222'


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding='utf-8')


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding='utf-8'))


def _entity(uid: str, name: str) -> dict:
    return {
        'uuid': uid,
        'labels': ['Entity', 'Software'],
        'props': {
            'uuid': uid,
            'group_id': GROUP,
            'name': name,
            owner.prop('scope'): 'project',
            'created_at': {'$t': 'datetime', 'v': '2026-12-01T00:00:00Z'},
        },
    }


def _seed_ready_packet(ws: Path, pid: str, focus_title: str,
                       surv_uid: str, surv_name: str, ret_uid: str, ret_name: str,
                       ep_surv: str, ep_ret: str) -> None:
    pass_dir = ws / 'runs' / pid / 'pass1'
    pass_dir.mkdir(parents=True, exist_ok=True)
    journal = Journal(pass_dir, {'model': 'local-model', 'max_calls': None, 'token_budget': None})
    try:
        src_ref = f'chat:{pid}'
        quote_surv = f'{surv_name} is the canonical tool name.'
        quote_ret = f'{ret_name} duplicates {surv_name}.'
        claims_reply = {
            'group': GROUP,
            'results': [
                {
                    'node_uuid': surv_uid,
                    'available': True,
                    'node': {'uuid': surv_uid, 'name': surv_name, 'labels': ['Entity', 'Software']},
                    'claims': [{
                        'uuid': f'claim-{surv_uid[-4:]}',
                        'kind': 'DECISION',
                        'statement': quote_surv,
                        'source_ref': src_ref,
                        'evidence': [{
                            'episode': ep_surv,
                            'source_ref': src_ref,
                            'native_id': f'msg-{pid}-1',
                            'role': 'user',
                            'quote': quote_surv,
                            'verbatim': True,
                        }],
                    }],
                },
                {
                    'node_uuid': ret_uid,
                    'available': True,
                    'node': {'uuid': ret_uid, 'name': ret_name, 'labels': ['Entity', 'Software']},
                    'claims': [{
                        'uuid': f'claim-{ret_uid[-4:]}',
                        'kind': 'DECISION',
                        'statement': quote_ret,
                        'source_ref': src_ref,
                        'evidence': [{
                            'episode': ep_ret,
                            'source_ref': src_ref,
                            'native_id': f'msg-{pid}-2',
                            'role': 'user',
                            'quote': quote_ret,
                            'verbatim': True,
                        }],
                    }],
                },
            ],
        }
        episodes_reply = {
            'episodes': [
                {
                    'uuid': ep_surv,
                    'group_id': GROUP,
                    'content': quote_surv,
                    'metadata': {
                        owner.prop('source_ref'): src_ref,
                        owner.prop('actor_role'): 'user',
                        owner.prop('body_sha256'): hashlib.sha256(quote_surv.encode()).hexdigest(),
                        owner.prop('native_metadata'): {'id': f'msg-{pid}-1', 'role': 'user'},
                    },
                },
                {
                    'uuid': ep_ret,
                    'group_id': GROUP,
                    'content': quote_ret,
                    'metadata': {
                        owner.prop('source_ref'): src_ref,
                        owner.prop('actor_role'): 'user',
                        owner.prop('body_sha256'): hashlib.sha256(quote_ret.encode()).hexdigest(),
                        owner.prop('native_metadata'): {'id': f'msg-{pid}-2', 'role': 'user'},
                    },
                },
            ],
        }
        journal.event('graph_read', {
            'request': {'tool': 'get_node_claims', 'arguments': {'node_uuids': [surv_uid, ret_uid]}, 'group': GROUP},
            'result': claims_reply,
        })
        journal.event('graph_read', {
            'request': {'tool': 'get_source_episodes', 'arguments': {'episode_uuids': [ep_surv, ep_ret]}, 'group': GROUP},
            'result': episodes_reply,
        })
    finally:
        journal.db.close()

    _write_json(pass_dir / 'attempt.json', {'status': 'complete', **SCOPE})
    _write_json(pass_dir / 'config.json', {'model': 'local-model'})
    _write_json(pass_dir / 'result.json', {
        'status': 'proposal',
        'model': 'local-model',
        'plan': {
            'summary': f'Merge {ret_name} into {surv_name}.',
            'decisions': [
                {
                    'node_uuid': surv_uid,
                    'node_name': surv_name,
                    'node_types': ['Software'],
                    'action': 'keep',
                    'target_uuid': None,
                    'new_name': None,
                    'episode_uuids': [ep_surv],
                    'reason': 'Canonical software anchor.',
                },
                {
                    'node_uuid': ret_uid,
                    'node_name': ret_name,
                    'node_types': ['Software'],
                    'action': 'merge',
                    'target_uuid': surv_uid,
                    'new_name': None,
                    'episode_uuids': [ep_ret],
                    'target_episode_uuids': [ep_surv],
                    'reason': 'Duplicate software spelling.',
                },
            ],
            'pending_node_uuids': [],
        },
        **SCOPE,
    })


@pytest.fixture
def staged_workspace(tmp_path, monkeypatch):
    ws = tmp_path / 'reconcile-ws'
    bk = tmp_path / 'backup'
    bk.mkdir()
    nodes = {
        n['uuid']: n
        for n in [
            _entity(NODE_A1, 'Widget Alpha'),
            _entity(NODE_A2, 'widget alpha'),
            _entity(NODE_B1, 'Widget Beta'),
            _entity(NODE_B2, 'widget beta'),
            _entity(NODE_C1, 'Widget Gamma'),
            _entity(NODE_C2, 'widget gamma'),
        ]
    }
    packets = [
        {'packet_id': PKT_A, 'kind': 'same_type_duplicates', 'focus_title': 'Widget Alpha'},
        {'packet_id': PKT_B, 'kind': 'same_type_duplicates', 'focus_title': 'Widget Beta'},
        {'packet_id': PKT_C, 'kind': 'same_type_duplicates', 'focus_title': 'Widget Gamma'},
    ]
    _write_json(ws / 'packets.json', {'packets': packets, 'total_graph_entities': 6, **SCOPE})
    for pkt in packets:
        _write_json(ws / 'packets' / f"{pkt['packet_id']}.json", dict(pkt, **SCOPE))

    _seed_ready_packet(ws, PKT_A, 'Widget Alpha', NODE_A1, 'Widget Alpha', NODE_A2, 'widget alpha', EP_A1, EP_A2)
    _seed_ready_packet(ws, PKT_B, 'Widget Beta', NODE_B1, 'Widget Beta', NODE_B2, 'widget beta', EP_B1, EP_B2)
    _seed_ready_packet(ws, PKT_C, 'Widget Gamma', NODE_C1, 'Widget Gamma', NODE_C2, 'widget gamma', EP_C1, EP_C2)

    monkeypatch.setattr(pipeline, 'GROUP', GROUP)
    monkeypatch.setattr(graph_evidence, 'GROUP', GROUP)
    monkeypatch.setattr(fold, 'GROUP', GROUP)
    monkeypatch.setattr(rc, 'G', GROUP)
    monkeypatch.setattr(pipeline, '_scope', lambda: dict(SCOPE))
    monkeypatch.setattr(pipeline, '_active_owner_yield', lambda: None)
    monkeypatch.setattr(pipeline, 'LATEST_POINTER', tmp_path / 'latest.json')

    @contextmanager
    def fake_driver():
        class _Session:
            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        yield SimpleNamespace(session=lambda **_kw: _Session())

    monkeypatch.setattr(backup, 'driver', fake_driver)
    monkeypatch.setattr(
        fold, 'read_touched',
        lambda _s, ids: ([copy.deepcopy(nodes[u]) for u in sorted(set(ids)) if u in nodes], []),
    )
    monkeypatch.setattr(fold, 'read_reconcile_topology', lambda _s: ([], {}))
    monkeypatch.setattr(fold, 'read_identities', lambda _s, _ids: {'nodes': [], 'relationships': []})
    monkeypatch.setattr(fold, 'read_edge_types', lambda _s, _ids: {})
    return ws, bk


def _dir_snapshot(folder: Path) -> dict[str, bytes]:
    return {
        p.relative_to(folder).as_posix(): p.read_bytes()
        for p in sorted(folder.rglob('*'))
        if p.is_file()
    }


def test_stage_exclude_packets_cli_and_file_comments_unmatched_and_non_destructive(staged_workspace, monkeypatch):
    ws, bk = staged_workspace
    pkt_b_before = _dir_snapshot(ws / 'runs' / PKT_B)

    # Baseline full stage (no exclusions): all 3 packets staged, no exclusion keys added to plan['source'].
    full_summary = pipeline.cmd_stage(Namespace(workspace=ws, backup=bk))
    full_plan = _read_json(ws / 'staged' / 'plan.json')
    assert full_summary['counts']['packets_staged_ready'] == 3
    assert full_summary['counts']['packets_excluded'] == 0
    assert full_summary['excluded_packets'] == []
    assert full_summary['unmatched_exclude_packets'] == []
    assert 'excluded_packets' not in full_plan['source']
    assert 'unmatched_exclude_packets' not in full_plan['source']
    assert full_plan['plan_digest'] == rc.canonical(full_plan)

    # Exclude PKT_B via --exclude-packets plus an unmatched ID via --exclude-file (with BOM, comments, blank lines).
    exclude_file = ws / 'excludes.txt'
    exclude_file.write_text(
        '\ufeff# Leading comment line\n'
        '\n'
        f'  {PKT_C}   # inline comment explaining why\n'
        '   \n'
        'pkt-does-not-exist-999999\n'
        f'{PKT_C}\n',
        encoding='utf-8',
    )
    monkeypatch.setattr(
        sys,
        'argv',
        [
            'reconcile_pipeline.py', 'stage',
            '--workspace', str(ws),
            '--backup', str(bk),
            '--exclude-packets', f' {PKT_B} , ',
            '--exclude-file', str(exclude_file),
        ],
    )
    pipeline.main()

    summary = _read_json(ws / 'staged' / 'staged_summary.json')
    plan = _read_json(ws / 'staged' / 'plan.json')
    report = (ws / 'REPORT.md').read_text(encoding='utf-8')

    # Only PKT_A remains staged; PKT_B and PKT_C are omitted from operations and plan groups.
    assert summary['counts']['packets_staged_ready'] == 1
    assert summary['counts']['packets_excluded'] == 2
    assert summary['counts']['packets_evaluated_by_model'] == 1
    assert [op['packet_id'] for op in summary['operations']] == [PKT_A]
    assert [g['survivor'] for g in plan['groups']] == [NODE_A1]
    assert plan['plan_digest'] != full_plan['plan_digest']
    assert plan['plan_digest'] == rc.canonical(plan)
    assert summary['plan_digest'] == plan['plan_digest']

    # Principle #0 explicit exclusion audit trail in staged_summary.json, plan.json metadata, and REPORT.md.
    expected_excluded = sorted([PKT_B, PKT_C])
    assert summary['excluded_packets'] == expected_excluded
    assert summary['unmatched_exclude_packets'] == ['pkt-does-not-exist-999999']
    assert plan['source']['excluded_packets'] == expected_excluded
    assert plan['source']['unmatched_exclude_packets'] == ['pkt-does-not-exist-999999']
    assert PKT_B in report and PKT_C in report and 'pkt-does-not-exist-999999' in report

    # Underlying runs/<packet> directory on disk is strictly untouched.
    assert (ws / 'runs' / PKT_B).is_dir()
    assert (ws / 'runs' / PKT_C).is_dir()
    assert _dir_snapshot(ws / 'runs' / PKT_B) == pkt_b_before


def test_stage_exclude_digest_determinism_across_flags_order_and_file(staged_workspace):
    ws, bk = staged_workspace

    s1 = pipeline.cmd_stage(Namespace(
        workspace=ws, backup=bk,
        exclude_packets=[f'{PKT_C},{PKT_B}'],
        exclude_file=[],
    ))
    p1 = _read_json(ws / 'staged' / 'plan.json')

    s2 = pipeline.cmd_stage(Namespace(
        workspace=ws, backup=bk,
        exclude_packets=[PKT_B, PKT_C, PKT_B],
        exclude_file=[],
    ))
    p2 = _read_json(ws / 'staged' / 'plan.json')

    f = ws / 'order-reversed.txt'
    f.write_text(f'# comment\n\n{PKT_C}\n  {PKT_B}  \n', encoding='utf-8')
    s3 = pipeline.cmd_stage(Namespace(
        workspace=ws, backup=bk,
        exclude_packets=[],
        exclude_file=[f],
    ))
    p3 = _read_json(ws / 'staged' / 'plan.json')

    assert s1['plan_digest'] == s2['plan_digest'] == s3['plan_digest']
    assert p1['plan_digest'] == p2['plan_digest'] == p3['plan_digest'] == rc.canonical(p3)
    assert p1['source']['excluded_packets'] == [PKT_B, PKT_C]
    assert 'unmatched_exclude_packets' not in p1['source']


def test_stage_exclude_suppresses_excluded_packet_prior_exceptions_and_fails_closed_on_missing_file(staged_workspace):
    ws, bk = staged_workspace
    # Make PKT_B a failed packet so an unexcluded stage records a process_error exception.
    _write_json(ws / 'runs' / PKT_B / 'pass1' / 'attempt.json', {
        'status': 'process_error', 'error': 'simulated failure', **SCOPE,
    })

    s_fail = pipeline.cmd_stage(Namespace(workspace=ws, backup=bk))
    assert s_fail['status'] == 'incomplete'
    prior_exc = _read_json(ws / 'staged' / 'exceptions.json')['exceptions']
    assert any(ex['packet_id'] == PKT_B and ex['category'] == 'process_error' for ex in prior_exc)

    # Missing --exclude-file must fail closed BEFORE withdrawing the existing staged plan.
    saved_plan = (ws / 'staged' / 'plan.json').read_text(encoding='utf-8')
    with pytest.raises(SystemExit, match='Exclude file not found'):
        pipeline.cmd_stage(Namespace(
            workspace=ws, backup=bk, exclude_packets=[], exclude_file=[ws / 'missing-excludes.txt'],
        ))
    assert (ws / 'staged' / 'plan.json').read_text(encoding='utf-8') == saved_plan

    # Explicitly excluding PKT_B yields a clean 'complete' staged wave while naming PKT_B in excluded_packets.
    s_clean = pipeline.cmd_stage(Namespace(
        workspace=ws, backup=bk, exclude_packets=[PKT_B], exclude_file=[],
    ))
    assert s_clean['status'] == 'complete'
    assert s_clean['excluded_packets'] == [PKT_B]
    assert _read_json(ws / 'staged' / 'exceptions.json')['exceptions'] == []
    assert sorted(op['packet_id'] for op in s_clean['operations']) == [PKT_A, PKT_C]


def test_stage_exclude_does_not_bypass_already_applied_scope_check_or_count(staged_workspace):
    ws, bk = staged_workspace
    applied_path = ws / 'runs' / PKT_B / 'applied.json'

    # Case 1: Scoped applied.json -> counted as previously_applied, NOT excluded_packets; reported unmatched.
    _write_json(applied_path, {'plan_digest': 'prior-applied-digest', **SCOPE})
    summary = pipeline.cmd_stage(Namespace(
        workspace=ws, backup=bk, exclude_packets=[PKT_B], exclude_file=[],
    ))
    assert summary['counts']['packets_previously_applied'] == 1
    assert summary['counts']['packets_excluded'] == 0
    assert summary['excluded_packets'] == []
    assert summary['unmatched_exclude_packets'] == [PKT_B]
    assert summary['database'] == SCOPE['database']
    assert 'not present in unapplied workspace runs' in (ws / 'REPORT.md').read_text(encoding='utf-8')

    # Case 2: Unscoped legacy applied.json -> _check_scope still runs and clears published_scope.
    _write_json(applied_path, {'plan_digest': 'legacy-unscoped-digest'})
    summary_unscoped = pipeline.cmd_stage(Namespace(
        workspace=ws, backup=bk, exclude_packets=[PKT_B], exclude_file=[],
    ))
    assert summary_unscoped['counts']['packets_previously_applied'] == 1
    assert summary_unscoped['excluded_packets'] == []
    assert {k: summary_unscoped[k] for k in SCOPE} == dict.fromkeys(SCOPE)

    # Case 3: Wrong-database applied.json -> _check_scope refuses even when packet is in --exclude-packets.
    _write_json(applied_path, {'plan_digest': 'other-db-digest', **dict(SCOPE, database='other-neo4j')})
    with pytest.raises(ValueError, match='Reconciliation database differs'):
        pipeline.cmd_stage(Namespace(
            workspace=ws, backup=bk, exclude_packets=[PKT_B], exclude_file=[],
        ))


def test_stage_auto_loads_workspace_excluded_packets_and_merges_cli(staged_workspace, monkeypatch):
    ws, bk = staged_workspace
    assert pipeline.WORKSPACE_EXCLUDES_NAME == 'excluded_packets.txt'

    baseline = pipeline.cmd_stage(Namespace(workspace=ws, backup=bk))
    baseline_plan = _read_json(ws / 'staged' / 'plan.json')
    assert baseline['workspace_exclude_file'] is None
    assert 'workspace_exclude_file' not in baseline_plan['source']

    ws_excludes = ws / pipeline.WORKSPACE_EXCLUDES_NAME
    ws_excludes.write_text(
        '\ufeff# Persistent owner exclusions for Bucket-3 packets\n'
        '\n'
        f'  {PKT_B}  # held back after audit\n'
        f'{PKT_B}\n',
        encoding='utf-8',
    )
    expected_ws_path = pipeline._display_path(ws_excludes)

    # Auto-loaded by cmd_stage with no CLI exclude flags.
    auto_summary = pipeline.cmd_stage(Namespace(workspace=ws, backup=bk))
    auto_plan = _read_json(ws / 'staged' / 'plan.json')
    auto_report = (ws / 'REPORT.md').read_text(encoding='utf-8')
    assert auto_summary['workspace_exclude_file'] == expected_ws_path
    assert auto_summary['excluded_packets'] == [PKT_B]
    assert auto_summary['unmatched_exclude_packets'] == []
    assert auto_summary['counts']['packets_excluded'] == 1
    assert sorted(op['packet_id'] for op in auto_summary['operations']) == [PKT_A, PKT_C]
    assert auto_plan['source']['workspace_exclude_file'] == expected_ws_path
    assert auto_plan['source']['excluded_packets'] == [PKT_B]
    assert 'unmatched_exclude_packets' not in auto_plan['source']
    assert auto_plan['plan_digest'] == rc.canonical(auto_plan)
    assert auto_plan['plan_digest'] != baseline_plan['plan_digest']
    assert expected_ws_path in auto_report and PKT_B in auto_report

    # Merged cleanly (deduplicated, sorted) with explicit CLI --exclude-packets.
    monkeypatch.setattr(
        sys,
        'argv',
        [
            'reconcile_pipeline.py', 'stage',
            '--workspace', str(ws),
            '--backup', str(bk),
            '--exclude-packets', f'{PKT_C},{PKT_B}',
        ],
    )
    pipeline.main()
    merged_summary = _read_json(ws / 'staged' / 'staged_summary.json')
    merged_plan = _read_json(ws / 'staged' / 'plan.json')
    assert merged_summary['workspace_exclude_file'] == expected_ws_path
    assert merged_summary['excluded_packets'] == sorted([PKT_B, PKT_C])
    assert merged_summary['unmatched_exclude_packets'] == []
    assert merged_summary['counts']['packets_excluded'] == 2
    assert [op['packet_id'] for op in merged_summary['operations']] == [PKT_A]
    assert merged_plan['source']['workspace_exclude_file'] == expected_ws_path
    assert merged_plan['source']['excluded_packets'] == sorted([PKT_B, PKT_C])
    assert merged_plan['plan_digest'] == rc.canonical(merged_plan)


def test_stage_no_workspace_excludes_disables_autoload(staged_workspace, monkeypatch):
    ws, bk = staged_workspace
    ws_excludes = ws / pipeline.WORKSPACE_EXCLUDES_NAME
    ws_excludes.write_text(f'{PKT_B}\n', encoding='utf-8')

    monkeypatch.setattr(
        sys,
        'argv',
        [
            'reconcile_pipeline.py', 'stage',
            '--workspace', str(ws),
            '--backup', str(bk),
            '--no-workspace-excludes',
        ],
    )
    pipeline.main()
    summary = _read_json(ws / 'staged' / 'staged_summary.json')
    plan = _read_json(ws / 'staged' / 'plan.json')
    assert summary['workspace_exclude_file'] is None
    assert summary['excluded_packets'] == []
    assert summary['unmatched_exclude_packets'] == []
    assert summary['counts']['packets_staged_ready'] == 3
    assert 'workspace_exclude_file' not in plan['source']
    assert 'excluded_packets' not in plan['source']
    assert plan['plan_digest'] == rc.canonical(plan)

    # Explicit CLI --exclude-packets still applies when workspace excludes are disabled,
    # and a malformed/typo workspace exclude file is ignored under --no-workspace-excludes.
    ws_excludes.write_text('pkt-typo-ignored-when-disabled-999999\n', encoding='utf-8')
    cli_only = pipeline.cmd_stage(Namespace(
        workspace=ws, backup=bk, exclude_packets=[PKT_C], exclude_file=[], no_workspace_excludes=True,
    ))
    cli_plan = _read_json(ws / 'staged' / 'plan.json')
    assert cli_only['workspace_exclude_file'] is None
    assert cli_only['excluded_packets'] == [PKT_C]
    assert cli_only['unmatched_exclude_packets'] == []
    assert sorted(op['packet_id'] for op in cli_only['operations']) == [PKT_A, PKT_B]
    assert 'workspace_exclude_file' not in cli_plan['source']
    assert cli_plan['source']['excluded_packets'] == [PKT_C]


def test_sweep_forwards_workspace_and_cli_excludes_and_skips_excluded_runs(staged_workspace, monkeypatch):
    ws, bk = staged_workspace
    pkt_d = 'dup-widget-delta-444444'
    pkt_e = 'dup-widget-epsilon-555555'
    pkt_f = 'dup-widget-zeta-666666'

    # Make PKT_C a retryable process_error and add untouched manifest packets (pkt_d, pkt_e, pkt_f).
    _write_json(ws / 'runs' / PKT_C / 'pass1' / 'attempt.json', {
        'status': 'process_error', 'error': 'simulated failure', **SCOPE,
    })
    manifest = _read_json(ws / 'packets.json')
    manifest['packets'].extend([
        {'packet_id': pkt_d, 'kind': 'same_type_duplicates', 'focus_title': 'Widget Delta'},
        {'packet_id': pkt_e, 'kind': 'same_type_duplicates', 'focus_title': 'Widget Epsilon'},
        {'packet_id': pkt_f, 'kind': 'same_type_duplicates', 'focus_title': 'Widget Zeta'},
    ])
    _write_json(ws / 'packets.json', manifest)

    ws_excludes = ws / pipeline.WORKSPACE_EXCLUDES_NAME
    ws_excludes.write_text(f'# Hold back ready PKT_B, failed PKT_C, and untouched {pkt_f}\n{PKT_B}\n{PKT_C}\n{pkt_f}\n', encoding='utf-8')
    expected_ws_path = pipeline._display_path(ws_excludes)

    ran_batches: list[list[str]] = []

    def fake_run(ns):
        ran_batches.append(list(ns.packet_ids or []))
        return {'status': 'complete', 'selected': len(ns.packet_ids or []), 'runs': []}

    monkeypatch.setattr(pipeline, 'cmd_cluster', lambda _ns: None)
    monkeypatch.setattr(pipeline, 'cmd_run', fake_run)

    # Sweep with --retry-errors and CLI --exclude-file listing pkt_d:
    # - PKT_B (workspace-excluded ready) stays excluded in staged plan
    # - PKT_C (workspace-excluded failed) is NOT retried and its error is suppressed
    # - pkt_f (workspace-excluded untouched) is NOT run and recorded under excluded_packets
    # - pkt_d (CLI --exclude-file untouched) is NOT run and recorded under excluded_packets
    # - pkt_e (untouched, not excluded) IS selected for cmd_run
    cli_exclude_file = ws / 'sweep-cli-excludes.txt'
    cli_exclude_file.write_text(f'# CLI sweep exclude file\n{pkt_d}  # hold back delta\n', encoding='utf-8')
    monkeypatch.setattr(
        sys,
        'argv',
        [
            'reconcile_pipeline.py', 'sweep',
            '--workspace', str(ws),
            '--backup', str(bk),
            '--retry-errors',
            '--exclude-file', str(cli_exclude_file),
        ],
    )
    pipeline.main()

    assert ran_batches == [[pkt_e]]
    summary = _read_json(ws / 'staged' / 'staged_summary.json')
    plan = _read_json(ws / 'staged' / 'plan.json')
    assert summary['status'] == 'complete'
    assert summary['workspace_exclude_file'] == expected_ws_path
    assert summary['excluded_packets'] == sorted([PKT_B, PKT_C, pkt_d, pkt_f])
    assert summary['unmatched_exclude_packets'] == []
    assert [op['packet_id'] for op in summary['operations']] == [PKT_A]
    assert [g['survivor'] for g in plan['groups']] == [NODE_A1]
    assert plan['source']['workspace_exclude_file'] == expected_ws_path
    assert plan['source']['excluded_packets'] == sorted([PKT_B, PKT_C, pkt_d, pkt_f])
    assert plan['plan_digest'] == rc.canonical(plan)

    # Sweep with CLI --exclude-packets also skips and forwards cleanly.
    ran_batches.clear()
    monkeypatch.setattr(
        sys,
        'argv',
        [
            'reconcile_pipeline.py', 'sweep',
            '--workspace', str(ws),
            '--backup', str(bk),
            '--retry-errors',
            '--exclude-packets', pkt_d,
        ],
    )
    pipeline.main()
    assert ran_batches == [[pkt_e]]
    assert _read_json(ws / 'staged' / 'staged_summary.json')['excluded_packets'] == sorted([PKT_B, PKT_C, pkt_d, pkt_f])

    # Missing CLI --exclude-file on sweep fails closed BEFORE cmd_cluster or cmd_run.
    monkeypatch.setattr(pipeline, 'cmd_cluster', lambda _ns: (_ for _ in ()).throw(AssertionError('must fail before cmd_cluster')))
    with pytest.raises(SystemExit, match='Exclude file not found'):
        pipeline.cmd_sweep(Namespace(
            workspace=ws, backup=bk, limit=8, kind=None, max_calls=1,
            auto_apply=False, skip_backup_verification=False, merge_readiness=None,
            exclude_packets=[], exclude_file=[ws / 'missing-sweep-excludes.txt'], no_workspace_excludes=False,
        ))
    monkeypatch.setattr(pipeline, 'cmd_cluster', lambda _ns: None)

    # Sweep with --no-workspace-excludes ignores excluded_packets.txt during both run selection and staging.
    ran_batches.clear()
    monkeypatch.setattr(
        sys,
        'argv',
        [
            'reconcile_pipeline.py', 'sweep',
            '--workspace', str(ws),
            '--backup', str(bk),
            '--no-workspace-excludes',
            '--exclude-packets', f'{PKT_C},{pkt_d}',
        ],
    )
    pipeline.main()

    assert ran_batches == [[pkt_e, pkt_f]]
    override_summary = _read_json(ws / 'staged' / 'staged_summary.json')
    override_plan = _read_json(ws / 'staged' / 'plan.json')
    assert override_summary['status'] == 'complete'
    assert override_summary['workspace_exclude_file'] is None
    assert override_summary['excluded_packets'] == sorted([PKT_C, pkt_d])
    assert sorted(op['packet_id'] for op in override_summary['operations']) == [PKT_A, PKT_B]
    assert 'workspace_exclude_file' not in override_plan['source']
    assert override_plan['source']['excluded_packets'] == sorted([PKT_C, pkt_d])


def test_workspace_exclude_file_fail_closed_and_unrun_manifest_packet(staged_workspace, monkeypatch):
    ws, bk = staged_workspace
    ws_excludes = ws / pipeline.WORKSPACE_EXCLUDES_NAME
    expected_ws_path = pipeline._display_path(ws_excludes)

    # Case 1: Known-in-manifest-but-unrun packet ID skips cleanly and records under excluded_packets.
    pkt_unrun = 'dup-widget-unrun-666666'
    manifest = _read_json(ws / 'packets.json')
    manifest['packets'].append({'packet_id': pkt_unrun, 'kind': 'same_type_duplicates', 'focus_title': 'Widget Unrun'})
    _write_json(ws / 'packets.json', manifest)
    ws_excludes.write_text(f'{PKT_B}\n{pkt_unrun}\n', encoding='utf-8')

    unrun_summary = pipeline.cmd_stage(Namespace(workspace=ws, backup=bk))
    unrun_plan = _read_json(ws / 'staged' / 'plan.json')
    assert unrun_summary['status'] == 'complete'
    assert unrun_summary['workspace_exclude_file'] == expected_ws_path
    assert unrun_summary['excluded_packets'] == sorted([PKT_B, pkt_unrun])
    assert unrun_summary['unmatched_exclude_packets'] == []
    assert sorted(op['packet_id'] for op in unrun_summary['operations']) == [PKT_A, PKT_C]
    assert unrun_plan['source']['workspace_exclude_file'] == expected_ws_path
    assert unrun_plan['source']['excluded_packets'] == sorted([PKT_B, pkt_unrun])
    assert unrun_plan['plan_digest'] == rc.canonical(unrun_plan)

    saved_plan = (ws / 'staged' / 'plan.json').read_text(encoding='utf-8')
    saved_summary = (ws / 'staged' / 'staged_summary.json').read_text(encoding='utf-8')

    # Case 2: Unknown/typo ID in <workspace>/excluded_packets.txt fails closed in both stage and sweep,
    # preserving any prior valid staged plan and summary untouched on disk.
    ws_excludes.write_text(f'{PKT_B}\ndup-typo-unknown-999999\n', encoding='utf-8')
    with pytest.raises(SystemExit, match='unknown packet ID'):
        pipeline.cmd_stage(Namespace(workspace=ws, backup=bk))
    assert (ws / 'staged' / 'plan.json').read_text(encoding='utf-8') == saved_plan
    assert (ws / 'staged' / 'staged_summary.json').read_text(encoding='utf-8') == saved_summary

    monkeypatch.setattr(pipeline, 'cmd_cluster', lambda _ns: None)
    monkeypatch.setattr(pipeline, 'cmd_run', lambda _ns: (_ for _ in ()).throw(AssertionError('must fail before cmd_run')))
    with pytest.raises(SystemExit, match='unknown packet ID'):
        pipeline.cmd_sweep(Namespace(
            workspace=ws, backup=bk, limit=8, kind=None, max_calls=1,
            auto_apply=False, skip_backup_verification=False, merge_readiness=None,
        ))

    # Case 3: Already-applied ID in <workspace>/excluded_packets.txt fails closed in both stage and sweep
    # while preserving prior staged artifacts; wrong-scope applied.json still raises ValueError first.
    applied_path = ws / 'runs' / PKT_B / 'applied.json'
    _write_json(applied_path, {'plan_digest': 'prior-applied-digest', **SCOPE})
    ws_excludes.write_text(f'{PKT_B}\n', encoding='utf-8')
    with pytest.raises(SystemExit, match='already-applied packet ID'):
        pipeline.cmd_stage(Namespace(workspace=ws, backup=bk))
    assert (ws / 'staged' / 'plan.json').read_text(encoding='utf-8') == saved_plan
    assert (ws / 'staged' / 'staged_summary.json').read_text(encoding='utf-8') == saved_summary

    with pytest.raises(SystemExit, match='already-applied packet ID'):
        pipeline.cmd_sweep(Namespace(
            workspace=ws, backup=bk, limit=8, kind=None, max_calls=1,
            auto_apply=False, skip_backup_verification=False, merge_readiness=None,
        ))

    _write_json(applied_path, {'plan_digest': 'other-db-digest', **dict(SCOPE, database='other-neo4j')})
    with pytest.raises(ValueError, match='Reconciliation database differs'):
        pipeline.cmd_stage(Namespace(workspace=ws, backup=bk))
    assert (ws / 'staged' / 'plan.json').read_text(encoding='utf-8') == saved_plan
    assert (ws / 'staged' / 'staged_summary.json').read_text(encoding='utf-8') == saved_summary

    with pytest.raises(ValueError, match='Reconciliation database differs'):
        pipeline.cmd_sweep(Namespace(
            workspace=ws, backup=bk, limit=8, kind=None, max_calls=1,
            auto_apply=False, skip_backup_verification=False, merge_readiness=None,
        ))


def test_workspace_exclude_retired_packet_in_runs_but_absent_from_manifest(staged_workspace, monkeypatch):
    ws, bk = staged_workspace
    # Simulate a retired packet (present in runs/, removed from refreshed packets.json).
    manifest = _read_json(ws / 'packets.json')
    manifest['packets'] = [p for p in manifest['packets'] if p['packet_id'] != PKT_B]
    _write_json(ws / 'packets.json', manifest)

    ws_excludes = ws / pipeline.WORKSPACE_EXCLUDES_NAME
    ws_excludes.write_text(f'{PKT_B}\n', encoding='utf-8')
    expected_ws_path = pipeline._display_path(ws_excludes)

    stage_summary = pipeline.cmd_stage(Namespace(workspace=ws, backup=bk))
    stage_plan = _read_json(ws / 'staged' / 'plan.json')
    assert stage_summary['status'] == 'complete'
    assert stage_summary['workspace_exclude_file'] == expected_ws_path
    assert stage_summary['excluded_packets'] == [PKT_B]
    assert stage_summary['unmatched_exclude_packets'] == []
    assert sorted(op['packet_id'] for op in stage_summary['operations']) == [PKT_A, PKT_C]
    assert stage_plan['source']['excluded_packets'] == [PKT_B]
    assert stage_plan['plan_digest'] == rc.canonical(stage_plan)

    monkeypatch.setattr(pipeline, 'cmd_cluster', lambda _ns: None)
    monkeypatch.setattr(pipeline, 'cmd_run', lambda _ns: (_ for _ in ()).throw(AssertionError('no untouched packets to run')))
    sweep_summary = pipeline.cmd_sweep(Namespace(
        workspace=ws, backup=bk, limit=8, kind=None, max_calls=1,
        auto_apply=False, skip_backup_verification=False, merge_readiness=None,
    ))
    assert sweep_summary['status'] == 'complete'
    assert sweep_summary['workspace_exclude_file'] == expected_ws_path
    assert sweep_summary['excluded_packets'] == [PKT_B]
    assert sweep_summary['unmatched_exclude_packets'] == []
    assert sorted(op['packet_id'] for op in sweep_summary['operations']) == [PKT_A, PKT_C]


def test_exclude_file_rejects_directory_invalid_utf8_and_symlink(staged_workspace, monkeypatch):
    ws, bk = staged_workspace
    pipeline.cmd_stage(Namespace(workspace=ws, backup=bk))
    saved_plan = (ws / 'staged' / 'plan.json').read_text(encoding='utf-8')
    saved_summary = (ws / 'staged' / 'staged_summary.json').read_text(encoding='utf-8')
    ws_excludes = ws / pipeline.WORKSPACE_EXCLUDES_NAME

    monkeypatch.setattr(pipeline, 'cmd_cluster', lambda _ns: (_ for _ in ()).throw(AssertionError('must fail before cmd_cluster')))

    # 1. Directory at <workspace>/excluded_packets.txt and on CLI --exclude-file.
    ws_excludes.mkdir()
    with pytest.raises(SystemExit, match='not a regular file'):
        pipeline.cmd_stage(Namespace(workspace=ws, backup=bk))
    assert (ws / 'staged' / 'plan.json').read_text(encoding='utf-8') == saved_plan
    assert (ws / 'staged' / 'staged_summary.json').read_text(encoding='utf-8') == saved_summary

    with pytest.raises(SystemExit, match='not a regular file'):
        pipeline.cmd_sweep(Namespace(
            workspace=ws, backup=bk, limit=8, kind=None, max_calls=1,
            auto_apply=False, skip_backup_verification=False, merge_readiness=None,
        ))

    cli_dir = ws / 'exclude-dir'
    cli_dir.mkdir()
    with pytest.raises(SystemExit, match='not a regular file'):
        pipeline.cmd_stage(Namespace(
            workspace=ws, backup=bk, exclude_packets=[], exclude_file=[cli_dir], no_workspace_excludes=True,
        ))
    ws_excludes.rmdir()

    # 2. Invalid UTF-8 bytes in <workspace>/excluded_packets.txt and on CLI --exclude-file.
    ws_excludes.write_bytes(b'\xff\xfe\x80invalid-utf8\n')
    with pytest.raises(SystemExit, match='Failed to read exclude file'):
        pipeline.cmd_stage(Namespace(workspace=ws, backup=bk))
    assert (ws / 'staged' / 'plan.json').read_text(encoding='utf-8') == saved_plan
    assert (ws / 'staged' / 'staged_summary.json').read_text(encoding='utf-8') == saved_summary

    bad_cli = ws / 'bad-utf8-excludes.txt'
    bad_cli.write_bytes(b'\xff\xfe\x80invalid-utf8\n')
    with pytest.raises(SystemExit, match='Failed to read exclude file'):
        pipeline.cmd_stage(Namespace(
            workspace=ws, backup=bk, exclude_packets=[], exclude_file=[bad_cli], no_workspace_excludes=True,
        ))
    ws_excludes.unlink()

    # 3. Symlink at <workspace>/excluded_packets.txt (real symlink where OS allows, else mocked is_symlink).
    target_file = ws / 'real-excludes.txt'
    target_file.write_text(f'{PKT_B}\n', encoding='utf-8')
    try:
        ws_excludes.symlink_to(target_file)
    except OSError:
        ws_excludes.write_text(f'{PKT_B}\n', encoding='utf-8')
        orig_is_symlink = Path.is_symlink
        monkeypatch.setattr(Path, 'is_symlink', lambda self: True if self == ws_excludes else orig_is_symlink(self))

    with pytest.raises(SystemExit, match='must not be a symlink'):
        pipeline.cmd_stage(Namespace(workspace=ws, backup=bk))
    assert (ws / 'staged' / 'plan.json').read_text(encoding='utf-8') == saved_plan
    assert (ws / 'staged' / 'staged_summary.json').read_text(encoding='utf-8') == saved_summary

    with pytest.raises(SystemExit, match='must not be a symlink'):
        pipeline.cmd_sweep(Namespace(
            workspace=ws, backup=bk, limit=8, kind=None, max_calls=1,
            auto_apply=False, skip_backup_verification=False, merge_readiness=None,
        ))



