"""Offline unit and CLI contract tests for the opt-in clean-room `resonance` lens and resonance intake seams."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

from jsonschema import Draft202012Validator
import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _clean_split_env(state_dir: Path, cfg: Path) -> dict[str, str]:
    screen_file = state_dir / 'data' / 'screen.txt'
    if not screen_file.exists():
        screen_file.parent.mkdir(parents=True, exist_ok=True)
        screen_file.write_text('pattern: (?i)MATTER-[0-9]{4}\n', encoding='utf-8')
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith(('WARY_', 'OPENAI_', 'GRAPHITI_'))
    }
    env.update(
        WARY_NO_DOTENV='1',
        WARY_CONFIG=str(cfg),
        WARY_STATE_ROOT=str(state_dir),
        WARY_OWNER_NAME='Alex',
        WARY_OWNER_ROLE='alex',
        WARY_OWNER_SLUG='alex',
        WARY_SCHEMA_PREFIX='wary',
        PYTHONPATH=str(ROOT),
    )
    return env


def _apply_clean_env(monkeypatch, state_dir: Path, cfg: Path) -> dict[str, str]:
    env = _clean_split_env(state_dir, cfg)
    for k in list(os.environ):
        if k.startswith(('WARY_', 'OPENAI_', 'GRAPHITI_')):
            monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        if k.startswith(('WARY_', 'OPENAI_', 'GRAPHITI_')):
            monkeypatch.setenv(k, v)
    return env


def _sample_messages() -> list[dict]:
    return [
        {
            'n': 1,
            'id': 'm1',
            'role': 'user',
            'speaker': 'Alex',
            'at': '2026-12-10T10:00:00+00:00',
            'text': 'Can we avoid rewriting the existing ledger IDs when migrating?',
        },
        {
            'n': 2,
            'id': 'm2',
            'role': 'assistant',
            'speaker': 'Assistant',
            'at': '2026-12-10T10:00:10+00:00',
            'text': 'Fixing it by prefixing new ledger ids as L45 keeps every existing row untouched.',
        },
        {
            'n': 3,
            'id': 'm3',
            'role': 'user',
            'speaker': 'Alex',
            'at': '2026-12-10T10:00:25+00:00',
            'text': (
                '> Fixing it by prefixing new ledger ids as L45 keeps every existing row untouched.\n\n'
                'Good looks. That is ideal, build it out.'
            ),
        },
        {
            'n': 4,
            'id': 'm4',
            'role': 'assistant',
            'speaker': 'Assistant',
            'at': '2026-12-10T10:00:45+00:00',
            'text': 'I already flagged and cut the duplicate paragraph in the draft I just sent.',
        },
        {
            'n': 5,
            'id': 'm5',
            'role': 'user',
            'speaker': 'Alex',
            'at': '2026-12-10T10:01:00+00:00',
            'text': (
                '@[Quote] good man.\n\n'
                '@[Quote] is a [Text Block]:\n'
                'I already flagged and cut the duplicate paragraph in the draft I just sent.'
            ),
        },
    ]


def test_resonance_lens_registration_prefilter_and_materialization(tmp_path, monkeypatch):
    from wary.extract import lenses, live_ingest
    from wary.graph import identity, records
    from wary.intake import owner

    cfg = tmp_path / 'wary.yaml'
    cfg.write_text('{}\n', encoding='utf-8')
    _apply_clean_env(monkeypatch, tmp_path / 'state', cfg)
    monkeypatch.setattr(owner, '_CONFIG_CACHE', None)

    assert lenses.enabled_lenses() == []
    assert 'resonance' in lenses.LENS_SPECS
    assert 'resonance' in live_ingest.SUPPORTED_LENSES
    spec = lenses.LENS_SPECS['resonance']
    assert spec.prefix == 'RS'
    assert spec.kinds == ('RESONANCE',)
    assert spec.identity_family == 'resonance'
    assert identity.family('RESONANCE') == 'resonance'
    assert spec.owner_only is True
    assert spec.wording_reviewed is True
    assert 'Assistant' not in spec.allowed_subject_types
    monkeypatch.setattr(owner, 'SCHEMA_PREFIX', 'alt')
    assert owner.schema_text('wary-resonance') == 'alt-resonance'
    monkeypatch.setattr(owner, 'SCHEMA_PREFIX', 'wary')

    monkeypatch.setenv('WARY_LENSES', 'resonance')
    assert lenses.enabled_lenses() == ['resonance']

    # Lossless structural prefilter skips 1-turn or assistant-less full chats,
    # while allowing incremental grown-source slices (`min(n) > 1`) with owner turns.
    assert spec.prefilter([{'n': 1, 'role': 'user', 'text': 'Ideal hot tub temp?'}]) is False
    assert spec.prefilter([{'n': 1, 'role': 'assistant', 'text': 'Hello.'}]) is False
    assert spec.prefilter([{'n': 11, 'role': 'user', 'text': 'Good looks!'}]) is True
    assert spec.prefilter([{'n': 11, 'role': 'assistant', 'text': 'Done.'}]) is False
    msgs = _sample_messages()
    assert spec.prefilter(msgs) is True

    pkt = lenses.build_live_packet('resonance', msgs)
    assert pkt is not None
    assert pkt['list_key'] == 'resonances'
    assert pkt['owner_only'] is True
    assert pkt['wording_reviewed'] is True
    Draft202012Validator.check_schema(pkt['schema'])
    assert '[3.2]' in pkt['source_text'] or '[3.1]' in pkt['source_text']
    assert '[2.1]' not in pkt['source_text']  # assistant turns unnumbered

    raw_output = {
        'resonances': [
            {
                'subject': 'Ledger ID prefixing',
                'subject_type': 'Topic',
                'what_landed': 'Prefixing new ledger IDs as L45 preserved existing rows cleanly.',
                'span': '3.2',
            },
            {
                'subject': 'Duplicate paragraph cut',
                'subject_type': 'Artifact',
                'what_landed': 'Proactively catching and cutting the duplicate paragraph before review.',
                'span': '5.1',
            },
            # Refusal cases:
            {
                'subject': 'Assistant',
                'subject_type': 'Topic',
                'what_landed': 'Generic subject should be refused.',
                'span': '3.2',
            },
            {
                'subject': 'Off-floor assistant span',
                'subject_type': 'Topic',
                'what_landed': 'Should fail owner floor check.',
                'span': '2.1',
            },
            {
                'subject': 'Quoted blockquote span',
                'subject_type': 'Topic',
                'what_landed': 'Should fail owner floor check on blockquote.',
                'span': '3.1',
            },
            {
                'subject': 'Out of bounds span',
                'subject_type': 'Topic',
                'what_landed': 'Should fail bounds check.',
                'span': '99.1',
            },
        ]
    }
    Draft202012Validator(pkt['schema']).validate(raw_output)
    accepted, refused = lenses.materialize_lens_output('resonance', raw_output, msgs)
    assert len(accepted) == 2
    assert len(refused) == 4

    r1, r2 = accepted
    assert r1['key'] == 'RS1'
    assert r1['kind'] == 'RESONANCE'
    assert r1['stance'] == 'stated'
    assert r1['lens'] == 'resonance'
    assert r1['valence'] == 'positive'
    assert r1['reason'] == ''
    assert 'Good looks.' in r1['evidence'][0]['quote']
    # Quoted blockquote in message 3 matched assistant message 2 verbatim.
    assert len(r1['evidence']) == 2
    assert r1['evidence'][1]['message'] == 2
    assert 'prefixing new ledger ids as L45' in r1['evidence'][1]['quote']

    assert r2['key'] == 'RS2'
    assert 'good man' in r2['evidence'][0]['quote'].lower()
    # Antigravity @[Quote] text block in message 5 matched assistant message 4 verbatim.
    assert len(r2['evidence']) == 2
    assert r2['evidence'][1]['message'] == 4
    assert 'flagged and cut the duplicate paragraph' in r2['evidence'][1]['quote']

    checked = records.validate({'records': accepted, 'coverage_gaps': ''}, msgs)
    assert checked['problems'] == []


def test_resonance_contract_served_side_and_brief_wins(tmp_path, monkeypatch):
    from wary.graph import records
    from wary.intake import owner
    from wary.recall import brief_patterns

    cfg = tmp_path / 'wary.yaml'
    cfg.write_text('{}\n', encoding='utf-8')
    _apply_clean_env(monkeypatch, tmp_path / 'state', cfg)
    monkeypatch.setattr(owner, '_CONFIG_CACHE', None)

    assert owner.contract('resonance') in records.SERVED
    assert owner.contract('resonance') in records.SIDE_CONTRACTS
    assert not owner.contract('resonance').startswith(owner.contract('record'))

    rows = [
        {
            'record': 'res:backfill1',
            'logical': 'res:backfill1',
            'contract': owner.contract('resonance'),
            'kind': 'RESONANCE',
            'current': True,
            'invalid_at': None,
            'relations': [],
            'stance': 'stated',
            'authored_by': 'user',
            'actor_role': 'alex',
            'source_ref': 'codex:chat-1',
            'subject': 'Ledger ID prefixing',
            'target_node_uuid': 'node-1',
            'statement': 'Alex expressed resonance with Ledger ID prefixing: preserved existing rows cleanly.',
            'valid_at': '2026-12-10T10:00:25+00:00',
            'evidence': [
                {
                    'verbatim': True,
                    'quoted': False,
                    'source_ref': 'codex:chat-1',
                    'quote': 'Good looks. That is ideal, build it out.',
                    'episode_uuid': 'ep-u3',
                    'conversation_id': 'conv-1',
                    'actor_role': 'alex',
                },
                {
                    'verbatim': True,
                    'quoted': False,
                    'source_ref': 'codex:chat-1',
                    'quote': 'Fixing it by prefixing new ledger ids as L45 keeps every existing row untouched.',
                    'episode_uuid': 'ep-a2',
                    'conversation_id': 'conv-1',
                    'actor_role': 'assistant',
                },
            ],
        },
        {
            # Model-nominated observation remains excluded from brief_wins certification.
            'record': 'obs:1',
            'logical': 'obs:1',
            'contract': owner.contract('observation'),
            'kind': 'RESONANCE',
            'current': True,
            'invalid_at': None,
            'relations': [],
            'stance': 'stated',
            'authored_by': 'user',
            'actor_role': 'alex',
            'source_ref': 'codex:chat-2',
            'subject': 'Unverified obs',
            'target_node_uuid': 'node-2',
            'statement': 'Alex (resonance): "I like that!!"',
            'valid_at': '2026-12-10T10:05:00+00:00',
            'evidence': [
                {
                    'verbatim': True,
                    'quoted': False,
                    'source_ref': 'codex:chat-2',
                    'quote': 'I like that!!',
                    'episode_uuid': 'ep-u4',
                    'conversation_id': 'conv-2',
                    'actor_role': 'alex',
                },
            ],
        },
    ]
    out = brief_patterns.wins(rows, limit=10)
    assert out['total'] == 1
    assert out['items'][0]['record'] == 'res:backfill1'
    assert len(out['items'][0]['assistant_evidence']) == 1


def test_case_studies_classify_observation_act_understated_resonance():
    from wary.intake import case_studies

    positives = [
        {'classifications': ['reaction'], 'reaction': {'expression': 'Good looks'}},
        {'classifications': ['reaction'], 'reaction': {'expression': 'Good man. As you were'}},
        {'classifications': ['reaction'], 'reaction': {'expression': 'This sounds ideal, build it out'}},
        {'classifications': ['reaction'], 'reaction': {'expression': 'Beauty'}},
        {'classifications': ['reaction'], 'reaction': {'expression': 'Thats a heads up change'}},
        {'classifications': ['reaction'], 'reaction': {'expression': 'Nailed it'}},
        {'classifications': ['reaction'], 'reaction': {'expression': 'Spot on'}},
        {'classifications': ['reaction'], 'reaction': {'expression': 'Let it be so'}},
        {'classifications': ['reaction'], 'reaction': {'expression': 'I love that framing'}},
        {'classifications': ['reaction'], 'reaction': {'expression': '🍻'}},
        {'classifications': ['reaction'], 'reaction': {'expression': 'Approved 🤙'}},
        {'classifications': ['reaction'], 'reaction': {'expression': '🤜🤛'}},
        {'classifications': ['resonance'], 'reaction': {'expression': 'solid'}},
        {
            'classifications': ['reaction'],
            'reaction': {'expression': '🍻', 'meaning': 'positive resonance', 'meaning_basis': 'user_stated'},
        },
    ]
    for obs in positives:
        kind, valence = case_studies.classify_observation_act(obs)
        assert (kind, valence) == ('RESONANCE', 'positive'), obs

    negated_or_neutral = [
        {'classifications': ['reaction'], 'reaction': {'expression': 'So 1200 is not ideal'}},
        {'classifications': ['reaction'], 'reaction': {'expression': 'That is not an ideal solution'}},
        {'classifications': ['reaction'], 'reaction': {'expression': 'Not a clean improvement'}},
        {'classifications': ['reaction'], 'reaction': {'expression': 'Not high value'}},
        {'classifications': ['reaction'], 'reaction': {'expression': "I didn't think you nailed it"}},
        {'classifications': ['reaction'], 'reaction': {'expression': "I don't love that directory layout"}},
        {'classifications': ['reaction'], 'reaction': {'expression': "I don't think it nailed it"}},
        {'classifications': ['reaction'], 'reaction': {'expression': 'Good management is hard to find'}},
        {'classifications': ['reaction'], 'reaction': {'expression': 'Hotspot on the router'}},
        {'classifications': ['reaction'], 'reaction': {'expression': 'Ideal 😅'}},
        {'classifications': ['reaction'], 'reaction': {'expression': '😅'}},
        {'classifications': ['reaction'], 'reaction': {'expression': '🤜🤛🤙😓😳😪😅'}},
        {
            'classifications': ['reaction'],
            'reaction': {'expression': 'sure thing', 'meaning': 'ironic, not praise', 'meaning_basis': 'user_stated'},
        },
    ]
    for obs in negated_or_neutral:
        kind, _valence = case_studies.classify_observation_act(obs)
        assert kind != 'RESONANCE', obs

    # Multi-clause: negated earlier clause must not suppress valid praise or emoji in later clause.
    for obs in (
        {'classifications': ['reaction'], 'reaction': {'expression': 'Not ideal before, but you nailed it now'}},
        {'classifications': ['reaction'], 'reaction': {'expression': 'Not ideal before, 🍻'}},
    ):
        kind, valence = case_studies.classify_observation_act(obs)
        assert (kind, valence) == ('RESONANCE', 'positive'), obs

    mixed = {'classifications': ['correction', 'resonance'], 'reaction': {'expression': 'good man but fix X'}}
    kind, _valence = case_studies.classify_observation_act(mixed)
    assert kind == 'CORRECTION'


def test_resonance_multi_quote_attribution_scopes_to_cited_span(tmp_path, monkeypatch):
    from wary.extract import evidence_spans, lenses
    from wary.intake import owner

    cfg = tmp_path / 'wary.yaml'
    cfg.write_text('{}\n', encoding='utf-8')
    _apply_clean_env(monkeypatch, tmp_path / 'state', cfg)
    monkeypatch.setattr(owner, '_CONFIG_CACHE', None)

    msgs = [
        {
            'n': 1, 'id': 'm1', 'role': 'assistant', 'speaker': 'Assistant',
            'at': '2026-12-10T10:00:00+00:00',
            'text': 'Bad move: delete the whole production folder.\nGood move: snapshot and stage cleanly.',
        },
        {
            'n': 2, 'id': 'm2', 'role': 'user', 'speaker': 'Alex',
            'at': '2026-12-10T10:00:20+00:00',
            'text': (
                '> Bad move: delete the whole production folder.\n'
                'No, revert that immediately.\n\n'
                '> Good move: snapshot and stage cleanly.\n'
                'Good looks, nailed it.'
            ),
        },
        {
            'n': 3, 'id': 'm3', 'role': 'user', 'speaker': 'Alex',
            'at': '2026-12-10T10:00:40+00:00',
            'text': (
                'Good looks on the overall direction.\n\n'
                '> Bad move: delete the whole production folder.\n'
                'Fix that part though.'
            ),
        },
    ]
    m2_units = evidence_spans.units(msgs[1]['text'])
    good_idx = next(i for i, (s, e) in enumerate(m2_units, 1) if 'Good looks' in msgs[1]['text'][s:e])
    m3_units = evidence_spans.units(msgs[2]['text'])
    lead_idx = next(i for i, (s, e) in enumerate(m3_units, 1) if 'overall direction' in msgs[2]['text'][s:e])

    acc, ref = lenses.materialize_lens_output(
        'resonance',
        {
            'resonances': [
                {
                    'subject': 'Snapshot staging',
                    'subject_type': 'Topic',
                    'what_landed': 'Snapshotting and staging cleanly instead of deleting.',
                    'span': f'2.{good_idx}',
                },
                {
                    'subject': 'Overall direction',
                    'subject_type': 'Topic',
                    'what_landed': 'Right overall architecture direction.',
                    'span': f'3.{lead_idx}',
                },
            ]
        },
        msgs,
    )
    assert ref == []
    assert len(acc) == 2
    # Second quote attached, NOT the rejected first quote!
    assert len(acc[0]['evidence']) == 2
    assert 'snapshot and stage cleanly' in acc[0]['evidence'][1]['quote']
    assert 'delete the whole' not in acc[0]['evidence'][1]['quote']
    # Praise BEFORE an unrelated corrective quote attaches NO assistant quote!
    assert len(acc[1]['evidence']) == 1


def test_resonance_lens_offline_live_ingest_roundtrip(tmp_path):
    state_dir = tmp_path / 'state'
    cfg = tmp_path / 'wary.yaml'
    cfg.write_text('{}\n', encoding='utf-8')
    env = _clean_split_env(state_dir, cfg)

    session_file = tmp_path / 'rollout-2026-12-10T10-00-00-01b99999-1111-7222-8333-444444444444.jsonl'
    ref = 'codex:2026/12/10/rollout-2026-12-10T10-00-00-01b99999-1111-7222-8333-444444444444.jsonl'
    rows = [
        {
            'timestamp': '2026-12-10T10:00:00Z',
            'type': 'session_meta',
            'payload': {'id': '01b99999-1111-7222-8333-444444444444', 'timestamp': '2026-12-10T10:00:00Z'},
        },
        {
            'timestamp': '2026-12-10T10:00:05Z',
            'type': 'response_item',
            'payload': {
                'type': 'message',
                'id': 'msg-1',
                'role': 'user',
                'content': [{'type': 'input_text', 'text': 'How should we handle the ledger IDs?'}],
            },
        },
        {
            'timestamp': '2026-12-10T10:00:15Z',
            'type': 'response_item',
            'payload': {
                'type': 'message',
                'id': 'msg-2',
                'role': 'assistant',
                'phase': 'final_answer',
                'content': [{'type': 'output_text', 'text': 'Prefix new ledger IDs as L45 so old rows stay untouched.'}],
            },
        },
        {
            'timestamp': '2026-12-10T10:00:30Z',
            'type': 'response_item',
            'payload': {
                'type': 'message',
                'id': 'msg-3',
                'role': 'user',
                'content': [{'type': 'input_text', 'text': 'Good looks, ideal. Lock that prefixing approach in.'}],
            },
        },
    ]
    session_file.write_text('\n'.join(json.dumps(r) for r in rows) + '\n', encoding='utf-8')

    run_dir = tmp_path / 'live-run'
    prep = subprocess.run(
        [
            sys.executable, '-B', '-m', 'wary.extract.live_ingest', 'prepare',
            '--kind', 'codex',
            '--path', str(session_file),
            '--ref', ref,
            '--group', 'wary-dev-resonance',
            '--lenses', 'governing,principles,resonance',
            '--run', str(run_dir),
            '--approve',
            '--no-graph',
        ],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert prep.returncode == 0, f'prepare failed:\nSTDOUT: {prep.stdout}\nSTDERR: {prep.stderr}'
    manifest = json.loads((run_dir / 'live-manifest.json').read_text(encoding='utf-8'))
    assert manifest['status'] == 'prepared'
    assert 'resonance' in manifest['packets']

    outputs = run_dir / 'outputs'
    outputs.mkdir(parents=True, exist_ok=True)
    (outputs / 'governing.json').write_text(json.dumps({'records': [], 'coverage_gaps': ''}), encoding='utf-8')
    (outputs / 'principles.json').write_text(
        json.dumps({'records': [], 'overlaps': [], 'coverage_gaps': ''}), encoding='utf-8'
    )
    (outputs / 'resonance.json').write_text(
        json.dumps({
            'resonances': [
                {
                    'subject': 'Ledger ID prefixing',
                    'subject_type': 'Topic',
                    'what_landed': 'Prefixing new ledger IDs as L45 to keep old rows untouched.',
                    'span': '3.1',
                },
                {
                    'subject': 'Assistant',
                    'subject_type': 'Topic',
                    'what_landed': 'Generic subject must be refused into review queue.',
                    'span': '3.1',
                },
            ]
        }),
        encoding='utf-8',
    )

    commit = subprocess.run(
        [
            sys.executable, '-B', '-m', 'wary.extract.live_ingest', 'commit',
            '--run', str(run_dir),
            '--no-project',
        ],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert commit.returncode == 0, f'commit failed:\nSTDOUT: {commit.stdout}\nSTDERR: {commit.stderr}'
    receipt = json.loads(commit.stdout)
    assert receipt['layers']['resonance']['accepted'] == 1
    assert receipt['layers']['resonance']['refused'] == 1
    combined_path = Path(receipt.get('combined_path') or receipt['combined'])
    combined = json.loads(combined_path.read_text(encoding='utf-8'))
    assert 'resonance' in combined['layers']
    res_recs = [r for r in combined['records'] if r['kind'] == 'RESONANCE']
    assert [r['key'] for r in res_recs] == ['RS1']
    assert res_recs[0]['valence'] == 'positive'


def test_resonance_materializer_coerces_assistant_person_subject_type_to_topic(tmp_path, monkeypatch):
    from wary.extract import lenses
    from wary.intake import owner

    cfg = tmp_path / 'wary.yaml'
    cfg.write_text('{}\n', encoding='utf-8')
    _apply_clean_env(monkeypatch, tmp_path / 'state', cfg)
    monkeypatch.setattr(owner, '_CONFIG_CACHE', None)

    msgs = [
        {'n': 1, 'role': 'assistant', 'text': 'Killed the duplicate run cleanly.'},
        {'n': 2, 'role': 'user', 'text': "OK you seem like you've found the groove, thanks."},
    ]
    accepted, refused = lenses.materialize_lens_output(
        'resonance',
        {
            'resonances': [
                {
                    'subject': "Assistant's current workflow / groove",
                    'subject_type': 'Person',
                    'what_landed': 'Found an effective groove and cleaned up the duplicate run.',
                    'span': '2.1',
                }
            ]
        },
        msgs,
    )
    assert refused == []
    assert len(accepted) == 1
    assert accepted[0]['subject_type'] == 'Topic'


def test_resonance_records_plan_and_claim_roundtrip(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from wary.graph import records
    from wary.intake import owner

    cfg = tmp_path / 'wary.yaml'
    cfg.write_text('{}\n', encoding='utf-8')
    _apply_clean_env(monkeypatch, tmp_path / 'state', cfg)
    monkeypatch.setattr(owner, '_CONFIG_CACHE', None)

    blocks = [
        {'id': 'm1', 'role': 'assistant', 'speaker': 'Assistant', 'text': 'Prefixed IDs as L45.', 'at': datetime(2026, 12, 10, 10, 0, 0, tzinfo=timezone.utc)},
        {'id': 'm2', 'role': 'user', 'speaker': 'Alex', 'text': 'Good looks, ideal.', 'at': datetime(2026, 12, 10, 10, 0, 10, tzinfo=timezone.utc)},
    ]
    parts = [
        {'position': idx, 'messages': [b['id']], 'at': b['at'], 'body': f"{b['speaker']}: {b['text']}"}
        for idx, b in enumerate(blocks)
    ]
    artifact = {
        'contract': owner.contract('record'),
        'ref': 'codex:res-roundtrip',
        'extractor': 'test-model',
        'extraction_run': 'test-run',
        'records': [
            {
                'key': 'RS1',
                'kind': 'RESONANCE',
                'statement': 'Alex expressed resonance with Ledger ID prefixing: preserved old rows.',
                'subject': 'Ledger ID prefixing',
                'subject_type': 'Topic',
                'actor_role': 'alex',
                'actor_name': '',
                'stance': 'stated',
                'adoption': [],
                'changes': [],
                'conditions': '',
                'reason': '',
                'uncertainty': '',
                'evidence': [{'message': 2, 'quote': 'Good looks, ideal.', 'match': 'exact'}],
                'lens': 'resonance',
                'valence': 'positive',
                'review': 'code-checked, not reviewed',
            }
        ],
    }
    planned = records.plan('wary-dev-res-rt', {'ref': artifact['ref']}, artifact, parts, blocks)
    assert len(planned['edges']) == 1
    e = planned['edges'][0]
    assert e['name'] == 'RESONANCE'
    assert e['attributes'][owner.prop('lens')] == 'resonance'
    assert e['attributes']['valence'] == 'positive'

    claim_row = records.claim(SimpleNamespace(
        attributes=e['attributes'], name=e['name'], fact=e['fact'], uuid=e['uuid'],
        valid_at=e.get('valid_at'), invalid_at=None, source_node_uuid=e['source'], target_node_uuid=e['target'],
    ))
    assert claim_row['kind'] == 'RESONANCE'
    assert claim_row['valence'] == 'positive'
    assert claim_row['contract'] == owner.contract('record')
