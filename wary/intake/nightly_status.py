"""Read pending recurring and nightly inventory receipts without trusting scheduler exit codes."""
import json
from pathlib import Path


def _read(path):
    value = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(value, dict):
        raise ValueError('Inventory receipt is not an object')
    return value


def _entry(path, value, *, cut='unknown'):
    binding = value.get('binding') or {}
    if not isinstance(binding, dict):
        raise ValueError('Inventory binding is not an object')
    return dict(receipt=str(path), status=value.get('status') or 'unknown',
                stage=value.get('active_stage') or 'source completion',
                cut=binding.get('cut') or cut)


def pending_inventory(folder) -> list[dict]:
    """An active base checkpoint remains pending until its caller retires it.

    Completed companions without a base are historical evidence. Other orphaned
    companions remain visible so a failed or interrupted inventory is not lost.
    """
    folder = Path(folder)
    if not folder.is_dir():
        return []
    try:
        paths = sorted(path for path in folder.iterdir()
                       if path.name.startswith('unfinished-inventory-') and path.name.endswith('.json'))
    except OSError:
        return [dict(receipt=str(folder), status='unreadable', stage='inventory checkpoint', cut='unknown')]
    pending, paired = [], set()
    for base in (path for path in paths if not path.name.endswith('.follow-on.json')):
        companion = base.with_suffix('.follow-on.json')
        paired.add(companion)
        try:
            checkpoint = _read(base)
        except (OSError, ValueError):
            pending.append(dict(receipt=str(base), status='unreadable', stage='inventory checkpoint', cut='unknown'))
            continue
        cut = checkpoint.get('cut') or 'unknown'
        if not companion.exists():
            pending.append(dict(receipt=str(base), status='pending', stage='source completion', cut=cut))
            continue
        try:
            value = _read(companion)
            entry = _entry(companion, value, cut=cut)
            if value.get('status') == 'complete':
                entry.update(status='pending', stage='checkpoint retirement')
            pending.append(entry)
        except (OSError, ValueError):
            pending.append(dict(receipt=str(companion), status='unreadable', stage='unknown', cut=cut))
    for companion in (path for path in paths if path.name.endswith('.follow-on.json') and path not in paired):
        try:
            value = _read(companion)
            if value.get('status') != 'complete':
                pending.append(_entry(companion, value))
        except (OSError, ValueError):
            pending.append(dict(receipt=str(companion), status='unreadable', stage='unknown', cut='unknown'))
    return pending


def pending_recurring(state_dir) -> list[dict]:
    """Read public V1 recurring-schedule receipts (`recurring-pending.json` and `recurring-latest.json`)."""
    base = Path(state_dir)
    if not base.is_dir():
        return []
    pending: list[dict] = []
    pending_path = base / 'recurring-pending.json'
    covered_run = None
    if pending_path.exists():
        try:
            checkpoint = _read(pending_path)
            run_dir = Path(checkpoint['run_dir']) if checkpoint.get('run_dir') else None
            covered_run = str(run_dir) if run_dir else None
            follow_path = run_dir / 'follow-on.json' if run_dir else None
            if follow_path is not None and follow_path.exists():
                follow = _read(follow_path)
                stage = follow.get('active_stage') or follow.get('reason') or 'follow-on'
                pending.append(dict(receipt=str(follow_path), status=follow.get('status') or 'pending',
                                    stage=stage, cut=run_dir.name if run_dir else 'unknown'))
            else:
                pending.append(dict(receipt=str(pending_path), status='pending',
                                    stage='recurring ingestion', cut=run_dir.name if run_dir else 'unknown'))
        except (OSError, ValueError):
            pending.append(dict(receipt=str(pending_path), status='unreadable',
                                stage='recurring checkpoint', cut='unknown'))
    latest_path = base / 'recurring-latest.json'
    if latest_path.exists():
        try:
            latest = _read(latest_path)
            if latest.get('status') in ('incomplete', 'daily_allowance_exhausted') and latest.get('run_dir') != covered_run:
                exports = latest.get('exports') or []
                if any(isinstance(row, dict) and row.get('exit_code') for row in exports):
                    stage = 'browser export'
                elif latest.get('capture_errors'):
                    stage = 'source capture'
                else:
                    follow = latest.get('follow_on') or {}
                    stage = follow.get('active_stage') or follow.get('reason') or latest.get('status') or 'recurring ingestion'
                pending.append(dict(receipt=str(latest_path), status=latest.get('status') or 'incomplete',
                                    stage=stage, cut=latest.get('completed_at') or 'unknown'))
        except (OSError, ValueError):
            pending.append(dict(receipt=str(latest_path), status='unreadable',
                                stage='recurring status', cut='unknown'))
    return pending
