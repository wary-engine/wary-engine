"""Scoped operational pause gates and recurring execution windows.

Separates operational schedule policy ("is this job paused or inside its allowed
execution window?") from hardware compute/VRAM admission (wary/extract/gpu.py)
and writer mutual-exclusion locks.

Storage:
  - Canonical scoped holds: <state_dir>/holds.json
  - Legacy compatibility:   <state_dir>/nightly.hold (read-only honored for scope 'nightly')

Exit codes for CLI `python -m wary.intake.holds check <scope>`:
  0 = allowed (not held and inside configured execution window)
  3 = gated (active scoped hold or outside configured execution window)
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
from typing import Any
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

if not __package__:
    _pkg_parent = str(Path(__file__).resolve().parents[2])
    if _pkg_parent not in sys.path:
        sys.path.insert(0, _pkg_parent)

from wary.intake import owner
from wary.intake.process_lock import atomic_write_text, locked

HOLDS_FILENAME = 'holds.json'
LEGACY_NIGHTLY_HOLD = 'nightly.hold'
HOLD_EXIT_CODE = 3
NIGHTLY_STATE_ENV = 'WARY_NIGHTLY_STATE_DIR'
NIGHTLY_CONFIG_ENV = 'WARY_NIGHTLY_CALLER_CONFIG'


class NightlyGateClosed(RuntimeError):
    """Caller Nightly policy refused new work before any dispatch/reservation."""
    not_sent = True

    def __init__(self, gate):
        self.gate = dict(gate)
        super().__init__(gate['reason'])


def _caller_error(reason, now=None):
    return dict(allowed=False, scope='nightly', status='held', corrupt=True,
                reason='Invalid Nightly caller context (fail-closed): ' + str(reason),
                hold=None, window=None, checked_at=_now_local(now).isoformat())


def _nightly_path(value):
    if not isinstance(value, (str, Path)) or not str(value).strip():
        raise ValueError('Nightly state directory is empty')
    path = Path(value)
    if not path.is_absolute():
        raise ValueError('Nightly state directory must be absolute')
    path = path.resolve(strict=True)
    if not path.is_dir():
        raise ValueError('Nightly state directory must be an existing directory')
    return path


def _caller_binding(key, value):
    if key == 'APPDATA' and value:
        return os.path.normcase(str(Path(value).resolve()))
    if key == 'PYTHONTZPATH' and value:
        return os.pathsep.join(os.path.normcase(str(Path(part).resolve())) for part in value.split(os.pathsep))
    return value


def _caller_config():
    path = owner.config_path()
    return dict(path=os.path.normcase(str(path.resolve())) if path is not None else None,
                bindings={key: _caller_binding(key, os.environ.get(key)) for key in
                          ('APPDATA', 'PYTHONTZPATH', 'WARY_NIGHTLY_WINDOW', 'WARY_NIGHTLY_TIMEZONE')})


def _check_caller_config(raw):
    context = json.loads(raw)
    if context != _caller_config():
        raise ValueError('Caller configuration path or environment binding changed')
    return context


def nightly_env(state_dir, env=None):
    """Copy a Nightly entry's environment, binding its existing state/config."""
    result = dict(os.environ if env is None else env)
    try:
        path = _nightly_path(state_dir)
        context = _caller_config()
        for source in (os.environ, result):
            marker = source.get(NIGHTLY_STATE_ENV)
            if marker is not None:
                if _nightly_path(marker) != path:
                    raise ValueError('Conflicting Nightly state directories')
                _check_caller_config(source.get(NIGHTLY_CONFIG_ENV))
        for key, expected in context['bindings'].items():
            if key in result and _caller_binding(key, result[key]) != expected:
                raise ValueError('Conflicting caller binding: ' + key)
            if expected is not None:
                result[key] = os.environ[key]
        if context['path'] is not None:
            for key in ('WARY_CONFIG', 'CONFIG_PATH'):
                if result.get(key) and os.path.normcase(str(Path(result[key]).resolve())) != context['path']:
                    raise ValueError('Conflicting caller configuration path')
            result['WARY_CONFIG'] = context['path']
        elif result.get('WARY_CONFIG') or result.get('CONFIG_PATH'):
            raise ValueError('Conflicting caller configuration path')
        result[NIGHTLY_STATE_ENV] = str(path)
        result[NIGHTLY_CONFIG_ENV] = json.dumps(context, sort_keys=True)
    except (ValueError, TypeError, OSError, RuntimeError) as exc:
        raise NightlyGateClosed(_caller_error(exc)) from None
    return result


def caller_nightly_gate(now=None):
    """Apply Nightly policy only to descendants carrying its process marker."""
    marker = os.environ.get(NIGHTLY_STATE_ENV)
    if marker is None:
        return None
    try:
        path = _nightly_path(marker)
        _check_caller_config(os.environ.get(NIGHTLY_CONFIG_ENV))
    except (ValueError, TypeError, OSError, RuntimeError) as exc:
        return _caller_error(exc, now)
    return check_gate('nightly', state_dir=path, now=now)

_SCOPE_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,31}$')
_HHMM_RE = re.compile(r'^([01]?\d|2[0-3]):([0-5]\d)$')
_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')


def _validate_scope(scope: str) -> str:
    cleaned = str(scope or '').strip().lower()
    if not _SCOPE_RE.fullmatch(cleaned):
        raise ValueError(f'Invalid hold scope {scope!r}: expected lowercase slug [a-z0-9_-]')
    return cleaned


def default_state_dir(state_dir: Path | str | None = None) -> Path:
    if state_dir is not None:
        return Path(state_dir)
    env_dir = owner.env('STATE_DIR')
    if env_dir:
        return Path(env_dir)
    root = owner.env('STATE_ROOT')
    if root:
        return Path(root) / 'data' / 'state'
    return owner.ROOT / 'data' / 'state'


def holds_file(state_dir: Path | str | None = None) -> Path:
    return default_state_dir(state_dir) / HOLDS_FILENAME


def legacy_nightly_hold_file(state_dir: Path | str | None = None) -> Path:
    return default_state_dir(state_dir) / LEGACY_NIGHTLY_HOLD


def _now_local(now: datetime | None = None, *, timezone_name: str | None = None) -> datetime:
    if timezone_name is not None:
        return (now if now is not None else datetime.now(timezone.utc)).astimezone(ZoneInfo(timezone_name))
    if now is None:
        return datetime.now().astimezone()
    if now.tzinfo is None:
        return now.astimezone()
    return now.astimezone()


def _parse_hhmm(raw: str) -> int:
    match = _HHMM_RE.fullmatch((raw or '').strip())
    if not match:
        raise ValueError(f'Invalid HH:MM time {raw!r}')
    return int(match.group(1)) * 60 + int(match.group(2))


def in_window(window_spec: str | list[str] | tuple[str, ...] | None, *, now: datetime | None = None,
              timezone_name: str | None = None) -> bool:
    """Return True when `now` (local clock) falls inside `window_spec`.

    Supported specs:
      - None, '', 'always', '*' -> always True
      - 'HH:MM-HH:MM'           -> single daily local interval (supports overnight wrap like '23:00-07:00')
      - comma-separated or list -> True if inside any interval
    """
    if window_spec is None:
        return True
    if isinstance(window_spec, str):
        stripped = window_spec.strip()
        if not stripped or stripped.lower() in ('always', '*', '24/7'):
            return True
        parts = [p.strip() for p in stripped.split(',') if p.strip()]
    else:
        parts = [str(p).strip() for p in window_spec if str(p).strip()]
        if not parts:
            return True

    cur = _now_local(now, timezone_name=timezone_name)
    mins = cur.hour * 60 + cur.minute
    for part in parts:
        if part.lower() in ('always', '*', '24/7'):
            return True
        start_raw, sep, end_raw = part.partition('-')
        if not sep:
            raise ValueError(f'Invalid execution window {part!r}; expected HH:MM-HH:MM or always')
        start_m = _parse_hhmm(start_raw)
        end_m = _parse_hhmm(end_raw)
        if start_m == end_m:
            return True
        if start_m < end_m:
            if start_m <= mins < end_m:
                return True
        else:
            if mins >= start_m or mins < end_m:
                return True
    return False


def _hold_is_active(entry: dict[str, Any], cur_local: datetime) -> bool:
    """Evaluate whether a single hold record is currently active at `cur_local`."""
    until = entry.get('until')
    date_str = entry.get('date')

    if isinstance(until, str):
        u_clean = until.strip()
        if u_clean.lower() in ('lifted', 'manual', 'indefinite'):
            return True
        if _DATE_RE.fullmatch(u_clean):
            return cur_local.strftime('%Y-%m-%d') <= u_clean
        if u_clean:
            try:
                dt = datetime.fromisoformat(u_clean.replace('Z', '+00:00'))
            except ValueError as exc:
                raise ValueError(f'Invalid hold until timestamp {u_clean!r}') from exc
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=cur_local.tzinfo)
            return cur_local < dt.astimezone(cur_local.tzinfo)

    if isinstance(date_str, str) and date_str.strip():
        d_clean = date_str.strip()
        if not _DATE_RE.fullmatch(d_clean):
            raise ValueError(f'Invalid hold date {d_clean!r}')
        return cur_local.strftime('%Y-%m-%d') == d_clean

    # An entry with neither date nor until is malformed; fail closed rather than silently bypassing.
    raise ValueError('Hold entry must specify "until" or "date"')


def _read_json_strict(path: Path) -> Any:
    raw = path.read_text(encoding='utf-8-sig')
    return json.loads(raw)


def _load_legacy_nightly_hold(state_dir: Path, cur_local: datetime) -> dict[str, Any] | None:
    path = legacy_nightly_hold_file(state_dir)
    if not path.is_file():
        return None
    data = _read_json_strict(path)
    if not isinstance(data, dict):
        raise ValueError(f'Legacy hold file {path} must be a JSON object')
    entry = {
        'scope': 'nightly',
        'until': data.get('until'),
        'date': data.get('date'),
        'reason': str(data.get('reason') or 'Owner nightly hold').strip(),
        'set_at': data.get('set_at'),
        'set_by': data.get('set_by') or 'owner',
        'source': str(path),
        'legacy': True,
    }
    entry['active'] = _hold_is_active(entry, cur_local)
    return entry


def list_holds(*, state_dir: Path | str | None = None, now: datetime | None = None,
               include_expired: bool = False, timezone_name: str | None = None) -> list[dict[str, Any]]:
    """Return normalized hold records from holds.json and legacy nightly.hold."""
    base = default_state_dir(state_dir)
    cur_local = _now_local(now, timezone_name=timezone_name)
    rows: list[dict[str, Any]] = []

    hfile = holds_file(base)
    if hfile.is_file():
        data = _read_json_strict(hfile)
        if not isinstance(data, dict) or not isinstance(data.get('holds', []), list):
            raise ValueError(f'Hold registry {hfile} must be a JSON object with a "holds" list')
        for item in data.get('holds', []):
            if not isinstance(item, dict):
                raise ValueError(f'Malformed hold record in {hfile}')
            scope = _validate_scope(str(item.get('scope') or ''))
            entry = {
                'scope': scope,
                'until': item.get('until'),
                'date': item.get('date'),
                'reason': str(item.get('reason') or f'Owner hold ({scope})').strip(),
                'set_at': item.get('set_at'),
                'set_by': item.get('set_by') or 'owner',
                'source': str(hfile),
                'legacy': False,
            }
            entry['active'] = _hold_is_active(entry, cur_local)
            if include_expired or entry['active']:
                rows.append(entry)

    legacy = _load_legacy_nightly_hold(base, cur_local)
    if legacy is not None and (include_expired or legacy['active']):
        rows.append(legacy)

    return rows


def active_hold(scope: str, *, state_dir: Path | str | None = None,
                now: datetime | None = None, timezone_name: str | None = None) -> dict[str, Any] | None:
    """Return the first active hold applying to `scope` (exact scope or 'all'), else None."""
    target = _validate_scope(scope)
    for row in list_holds(state_dir=state_dir, now=now, include_expired=False, timezone_name=timezone_name):
        if row['scope'] in (target, 'all'):
            return row
    return None


def is_held(scope: str, *, state_dir: Path | str | None = None, now: datetime | None = None) -> bool:
    return active_hold(scope, state_dir=state_dir, now=now) is not None


def configured_window(scope: str) -> str | list[str] | None:
    target = _validate_scope(scope)
    env_override = owner.env(f'{target.upper()}_WINDOW')
    if env_override is not None:
        return env_override.strip()
    sched = owner.load_config().get('schedule') or {}
    if isinstance(sched, dict):
        job_cfg = sched.get(target)
        if isinstance(job_cfg, dict) and job_cfg.get('window') is not None:
            return job_cfg.get('window')
    return None


def check_gate(scope: str, *, state_dir: Path | str | None = None,
               window: str | list[str] | None = None, now: datetime | None = None) -> dict[str, Any]:
    """Evaluate both scoped pause holds and execution window for `scope`."""
    target = _validate_scope(scope)
    cur_local = _now_local(now)
    try:
        timezone_name = owner.env(f'{target.upper()}_TIMEZONE')
        if timezone_name is None:
            schedule = owner.schedule_config(target)
            timezone_name = schedule.get('timezone')
        if timezone_name is not None and (not isinstance(timezone_name, str) or not timezone_name.strip()):
            raise ValueError('Execution timezone must be a nonempty IANA name')
        if timezone_name is not None:
            timezone_name = timezone_name.strip()
        cur_local = _now_local(now, timezone_name=timezone_name)
    except (ValueError, OSError, ZoneInfoNotFoundError) as exc:
        return dict(allowed=False, scope=target, status='held', corrupt=True,
                    reason=f'Execution window configuration invalid (fail-closed): {exc}',
                    hold=None, window=None, checked_at=cur_local.isoformat())
    try:
        hold = active_hold(target, state_dir=state_dir, now=cur_local, timezone_name=timezone_name)
    except (ValueError, OSError) as exc:
        return {
            'allowed': False,
            'scope': target,
            'status': 'held',
            'corrupt': True,
            'reason': f'Hold registry unreadable/corrupt (fail-closed): {exc}',
            'hold': None,
            'window': None,
            'checked_at': cur_local.isoformat(),
        }
    if hold is not None:
        return {
            'allowed': False,
            'scope': target,
            'status': 'held',
            'reason': hold['reason'],
            'hold': hold,
            'window': None,
            'checked_at': cur_local.isoformat(),
        }
    try:
        eff_window = window if window is not None else configured_window(target)
        allowed_now = in_window(eff_window, now=cur_local, timezone_name=timezone_name)
    except (ValueError, OSError) as exc:
        return {
            'allowed': False,
            'scope': target,
            'status': 'held',
            'corrupt': True,
            'reason': f'Execution window configuration invalid (fail-closed): {exc}',
            'hold': None,
            'window': None,
            'checked_at': cur_local.isoformat(),
        }
    if not allowed_now:
        return {
            'allowed': False,
            'scope': target,
            'status': 'outside_window',
            'reason': f'Outside configured {target} execution window ({eff_window}).',
            'hold': None,
            'window': eff_window,
            'checked_at': cur_local.isoformat(),
        }
    return {
        'allowed': True,
        'scope': target,
        'status': 'allowed',
        'reason': '',
        'hold': None,
        'window': eff_window,
        'checked_at': cur_local.isoformat(),
    }


def _write_holds_atomic(path: Path, entries: list[dict[str, Any]]) -> None:
    payload = {
        'schema': 'wary-holds-v1',
        'updated_at': datetime.now(timezone.utc).isoformat(),
        'holds': entries,
    }
    encoded = json.dumps(payload, indent=2, ensure_ascii=False) + '\n'
    atomic_write_text(path, encoded)


def set_hold(scope: str, *, until: str | None = None, date: str | None = None,
             reason: str = '', set_by: str = 'owner',
             state_dir: Path | str | None = None, now: datetime | None = None) -> dict[str, Any]:
    """Create or replace a scoped hold in holds.json (pruning expired entries)."""
    target = _validate_scope(scope)
    cur_local = _now_local(now)
    if not until and not date:
        until = 'lifted'
    entry: dict[str, Any] = {
        'scope': target,
        'reason': (reason or f'Owner hold ({target})').strip(),
        'set_at': cur_local.isoformat(),
        'set_by': (set_by or 'owner').strip(),
    }
    if until is not None:
        entry['until'] = until.strip()
    if date is not None:
        entry['date'] = date.strip()
    # Validate syntax eagerly before writing.
    _hold_is_active(entry, cur_local)

    base = default_state_dir(state_dir)
    hfile = holds_file(base)
    with locked(hfile.with_suffix('.lock'), timeout=10):
        existing: list[dict[str, Any]] = []
        if hfile.is_file():
            data = _read_json_strict(hfile)
            if isinstance(data, dict) and isinstance(data.get('holds'), list):
                for row in data['holds']:
                    if not isinstance(row, dict):
                        continue
                    if str(row.get('scope') or '').strip().lower() == target:
                        continue
                    try:
                        if _hold_is_active(row, cur_local):
                            existing.append(row)
                    except ValueError:
                        continue
        existing.append(entry)
        _write_holds_atomic(hfile, existing)
    return dict(entry, source=str(hfile))


def clear_hold(scope: str, *, state_dir: Path | str | None = None,
               include_legacy: bool = True) -> dict[str, Any]:
    """Remove matching hold entries from holds.json (and legacy nightly.hold when applicable)."""
    target = _validate_scope(scope)
    base = default_state_dir(state_dir)
    hfile = holds_file(base)
    removed = 0
    legacy_removed = False
    with locked(hfile.with_suffix('.lock'), timeout=10):
        if hfile.is_file():
            data = _read_json_strict(hfile)
            if isinstance(data, dict) and isinstance(data.get('holds'), list):
                kept = []
                for row in data['holds']:
                    row_scope = str((row or {}).get('scope') or '').strip().lower()
                    if target == 'all' or row_scope == target:
                        removed += 1
                    else:
                        kept.append(row)
                if kept:
                    _write_holds_atomic(hfile, kept)
                else:
                    hfile.unlink(missing_ok=True)
        if include_legacy and target in ('nightly', 'all'):
            legacy = legacy_nightly_hold_file(base)
            if legacy.is_file():
                legacy.unlink(missing_ok=True)
                legacy_removed = True
    return {'scope': target, 'removed': removed, 'legacy_removed': legacy_removed}


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description='Inspect and manage scoped Wary operational holds and execution windows.')
    ap.add_argument('--state-dir', type=Path, default=None, help='Override state directory (default: data/state).')
    sub = ap.add_subparsers(dest='command', required=True)

    p_check = sub.add_parser('check', help='Check whether a job scope is allowed to run now (exit 0=allowed, 3=gated).')
    p_check.add_argument('scope', help='Job scope, e.g. nightly, churn, reconcile, all.')
    p_check.add_argument('--window', default=None, help='Optional execution window override (HH:MM-HH:MM or always).')
    p_check.add_argument('--json', action='store_true', help='Print full JSON gate status.')

    p_set = sub.add_parser('set', help='Set a scoped operational hold.')
    p_set.add_argument('scope', help='Job scope, e.g. nightly, churn, reconcile, all.')
    p_set.add_argument('--until', default=None, help='"lifted" (manual), YYYY-MM-DD, or ISO timestamp.')
    p_set.add_argument('--date', default=None, help='Single local calendar day YYYY-MM-DD to hold.')
    p_set.add_argument('--reason', default='', help='Reason for the hold.')
    p_set.add_argument('--by', default='owner', help='Actor setting the hold.')

    p_clear = sub.add_parser('clear', help='Clear a scoped operational hold.')
    p_clear.add_argument('scope', help='Job scope to clear (or "all").')

    p_status = sub.add_parser('status', help='Show all holds (including expired).')
    p_status.add_argument('--all', action='store_true', help='Include expired holds.')
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == 'check':
        gate = check_gate(args.scope, state_dir=args.state_dir, window=args.window)
        if args.json:
            print(json.dumps(gate, ensure_ascii=False))
        elif not gate['allowed']:
            print(f"{gate['status']}: {gate['reason']}")
        return 0 if gate['allowed'] else HOLD_EXIT_CODE
    if args.command == 'set':
        entry = set_hold(args.scope, until=args.until, date=args.date, reason=args.reason,
                         set_by=args.by, state_dir=args.state_dir)
        print(json.dumps(entry, ensure_ascii=False))
        return 0
    if args.command == 'clear':
        res = clear_hold(args.scope, state_dir=args.state_dir)
        print(json.dumps(res, ensure_ascii=False))
        return 0
    if args.command == 'status':
        rows = list_holds(state_dir=args.state_dir, include_expired=args.all)
        print(json.dumps({'holds': rows}, indent=2, ensure_ascii=False))
        return 0
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
