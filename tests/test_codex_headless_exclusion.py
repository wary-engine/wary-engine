"""Focused unit tests verifying unified Codex non-human session exclusion."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path

import pytest

from wary.intake import personal_sources, recurring_sources, scrub


def _write_codex_rollout(
    root: Path,
    session_id: str,
    meta_extra: dict,
) -> tuple[Path, str, dict]:
    """Write a minimal valid Codex session_meta + dialogue JSONL rollout."""
    rel = Path('2026') / '12' / '19' / f'rollout-2026-12-19T13-00-00-{session_id}.jsonl'
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        'id': session_id,
        'timestamp': '2026-12-19T13:00:00.000Z',
        'cwd': str(root),
        **meta_extra,
    }
    records = [
        {
            'timestamp': '2026-12-19T13:00:00.000Z',
            'type': 'session_meta',
            'payload': payload,
        },
        {
            'timestamp': '2026-12-19T13:00:01.000Z',
            'type': 'response_item',
            'payload': {
                'id': f'msg-u-{session_id[:8]}',
                'type': 'message',
                'role': 'user',
                'content': [{'type': 'input_text', 'text': 'Check status of the build.'}],
            },
        },
        {
            'timestamp': '2026-12-19T13:00:02.000Z',
            'type': 'response_item',
            'payload': {
                'id': f'msg-a-{session_id[:8]}',
                'type': 'message',
                'role': 'assistant',
                'phase': 'final_answer',
                'content': [{'type': 'output_text', 'text': 'Build is green.'}],
            },
        },
    ]
    raw = '\n'.join(json.dumps(record) for record in records) + '\n'
    path.write_text(raw, encoding='utf-8')
    entry = {
        'kind': 'Codex session',
        'ref': 'codex:' + rel.as_posix(),
    }
    return path, raw, entry


def test_codex_non_human_reason_direct_and_precedence() -> None:
    assert personal_sources.codex_non_human_reason({}) is None
    assert personal_sources.codex_non_human_reason(
        {'originator': 'Codex Desktop', 'source': 'vscode', 'thread_source': 'user'}
    ) is None
    assert personal_sources.codex_non_human_reason(
        {
            'parent_thread_id': '019b1234-5678-7000-8000-000000000099',
            'thread_source': 'guardian_review',
            'originator': 'codex_exec',
            'source': 'exec',
        }
    ) == 'spawned agent conversation'
    assert personal_sources.codex_non_human_reason(
        {
            'thread_source': 'guardian_review',
            'originator': 'codex_exec',
            'source': 'exec',
        }
    ) == 'guardian or onboarding conversation'
    assert personal_sources.codex_non_human_reason(
        {'originator': 'codex_exec', 'source': 'exec', 'thread_source': 'user'}
    ) == 'headless codex exec conversation'


def test_headless_codex_exec_excluded_and_rejected_consistently(tmp_path: Path) -> None:
    session_id = '019b1234-5678-7000-8000-000000000001'
    path, raw, entry = _write_codex_rollout(
        tmp_path,
        session_id,
        {
            'originator': 'codex_exec',
            'source': 'exec',
            'thread_source': 'user',
        },
    )

    reason = recurring_sources._excluded_source(raw, 'Codex session', entry, path)
    assert reason == 'headless codex exec conversation'

    with pytest.raises(ValueError, match=r'subagent.*headless codex exec conversation'):
        personal_sources._session(raw, entry, path)


@pytest.mark.parametrize(
    ('session_id', 'meta_extra'),
    [
        (
            '019b1234-5678-7000-8000-000000000002',
            {'originator': 'codex_exec', 'source': 'cli', 'thread_source': 'user'},
        ),
        (
            '019b1234-5678-7000-8000-000000000003',
            {'originator': 'codex_cli', 'source': 'exec', 'thread_source': 'user'},
        ),
    ],
)
def test_headless_codex_exec_single_signal_excluded_and_rejected(
    tmp_path: Path,
    session_id: str,
    meta_extra: dict,
) -> None:
    path, raw, entry = _write_codex_rollout(tmp_path, session_id, meta_extra)

    assert recurring_sources._excluded_source(raw, 'Codex session', entry, path) == (
        'headless codex exec conversation'
    )
    with pytest.raises(ValueError, match=r'subagent.*headless codex exec conversation'):
        personal_sources._session(raw, entry, path)


@pytest.mark.parametrize(
    ('session_id', 'meta_extra', 'expected_reason'),
    [
        (
            '019b1234-5678-7000-8000-000000000010',
            {'originator': 'Codex Desktop', 'source': 'vscode', 'thread_source': 'guardian_review'},
            'guardian or onboarding conversation',
        ),
        (
            '019b1234-5678-7000-8000-000000000011',
            {'originator': 'Codex Desktop', 'source': 'vscode', 'thread_source': 'onboarding_checklist'},
            'guardian or onboarding conversation',
        ),
        (
            '019b1234-5678-7000-8000-000000000012',
            {
                'originator': 'Codex Desktop',
                'source': 'vscode',
                'thread_source': 'user',
                'parent_thread_id': '019b1234-5678-7000-8000-000000000099',
            },
            'spawned agent conversation',
        ),
    ],
)
def test_non_human_threads_rejected_and_excluded_consistently(
    tmp_path: Path,
    session_id: str,
    meta_extra: dict,
    expected_reason: str,
) -> None:
    path, raw, entry = _write_codex_rollout(tmp_path, session_id, meta_extra)

    assert recurring_sources._excluded_source(raw, 'Codex session', entry, path) == expected_reason
    with pytest.raises(ValueError) as exc_info:
        personal_sources._session(raw, entry, path)
    message = str(exc_info.value)
    assert 'subagent' in message
    assert expected_reason in message


def test_interactive_codex_desktop_session_accepted(tmp_path: Path) -> None:
    session_id = '019b1234-5678-7000-8000-000000000020'
    path, raw, entry = _write_codex_rollout(
        tmp_path,
        session_id,
        {
            'originator': 'Codex Desktop',
            'source': 'vscode',
            'thread_source': 'user',
        },
    )

    assert recurring_sources._excluded_source(raw, 'Codex session', entry, path) is None
    assert personal_sources._session(raw, entry, path) == session_id


def test_capture_sources_excludes_headless_and_guardian_admits_interactive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions_root = tmp_path / 'sessions'
    desktop_id = '019b1234-5678-7000-8000-000000000030'
    exec_id = '019b1234-5678-7000-8000-000000000031'
    guardian_id = '019b1234-5678-7000-8000-000000000032'

    _, _, desktop_entry = _write_codex_rollout(
        sessions_root,
        desktop_id,
        {'originator': 'Codex Desktop', 'source': 'vscode', 'thread_source': 'user'},
    )
    _, _, exec_entry = _write_codex_rollout(
        sessions_root,
        exec_id,
        {'originator': 'codex_exec', 'source': 'exec', 'thread_source': 'user'},
    )
    _, _, guardian_entry = _write_codex_rollout(
        sessions_root,
        guardian_id,
        {'originator': 'Codex Desktop', 'source': 'vscode', 'thread_source': 'guardian_review'},
    )

    manifest = tmp_path / 'state' / 'personal-sources.json'
    screen = tmp_path / 'screen.txt'
    screen.write_text('pattern: UNMATCHED_CODEX_EXCLUSION_SENTINEL\n', encoding='utf-8')
    monkeypatch.setattr(personal_sources, 'MANIFEST', manifest)
    monkeypatch.setattr(scrub, 'SCREEN_PATH', screen)
    monkeypatch.delenv('WARY_SCRUB_PATH', raising=False)
    monkeypatch.setenv('WARY_SCRUB_PATTERNS', '')

    result = recurring_sources.capture_sources(
        [{'kind': 'codex', 'path': str(sessions_root)}],
        tmp_path / 'run',
        approved_by=personal_sources.owner_name(),
        approved_at=datetime.now(timezone.utc).isoformat(),
    )

    assert result['errors'] == []
    assert result['refs'] == [desktop_entry['ref']]
    excluded_by_ref = {row['ref']: row['reason'] for row in result['excluded']}
    assert excluded_by_ref == {
        exec_entry['ref']: 'headless codex exec conversation',
        guardian_entry['ref']: 'guardian or onboarding conversation',
    }
