"""Opt-in durable request reservations; the ordinary ledger remains the cost report.

Enable WARY_CONCURRENT_BUDGET=1 only with no older in-flight requests.
The first reservation freezes existing ledger spend/calls. Every later request
must use this guard. Unsettled reservations survive restarts at their ceiling.
WARY_BUDGET_STRICT_TEXT=1 additionally refuses tools, external context
references and non-text/unknown input structures before reserving. Its text-only
ceiling does not estimate charges for images, files or tool execution.
Never delete the reservation file to resume a run or increase a budget; raise it:

    python wary/extract/concurrent_budget.py raise --ledger DIR/budget.jsonl --calls N
        [--dollars D] --by WHO --why WHY

then rerun with the same --calls/--dollars.

After a crash or kill, reservations of dead processes stay open at their ceiling and block `raise`. Close them first:

    python wary/extract/concurrent_budget.py reconcile --ledger DIR/budget.jsonl --by WHO --why WHY

A closed reservation keeps its ceiling as dollars and its call (status 'uncertain', noted): the request may have been billed.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import sys
import time
import uuid

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import holds, owner
from wary.intake.process_lock import locked, remaining_wait


def _now():
    return datetime.now(timezone.utc).isoformat()


def _write(path, state):
    temp = path.with_suffix(path.suffix + '.tmp')
    with temp.open('w', encoding='utf-8') as stream:
        json.dump(state, stream, ensure_ascii=False, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    temp.replace(path)


def _number(value):
    value = float(value)
    if not math.isfinite(value) or value < 0:
        raise ValueError('Budget amounts must be finite and nonnegative')
    return value


def _strict_text(body):
    """Only explicit text is covered by the serialized-text reservation ceiling."""
    def refuse(reason):
        raise SystemExit(f'budget: refused before sending: strict text budget does not cover {reason}')

    if body.get('tools'):
        refuse('tools')
    for name in ('previous_response_id', 'conversation', 'prompt'):
        if body.get(name):
            refuse(f'external context ({name})')
    if body.get('instructions') is not None and not isinstance(body['instructions'], str):
        refuse('non-text instructions')

    def content(value):
        if isinstance(value, str):
            return
        if not isinstance(value, list):
            refuse('unknown message content')
        for part in value:
            if (not isinstance(part, dict) or part.get('type') not in ('input_text', 'text')
                    or not isinstance(part.get('text'), str)
                    or set(part) - {'type', 'text', 'prompt_cache_breakpoint'}):
                refuse('non-text or unknown content parts')
            # The existing with_cache request shape adds this exact metadata to
            # explicit input text. The ceiling already prices every input token
            # at the full cache-write rate; this adds no unseen external input.
            if ('prompt_cache_breakpoint' in part and
                    (part['type'] != 'input_text' or part['prompt_cache_breakpoint'] != {'mode': 'explicit'})):
                refuse('unknown text cache metadata')

    value = body.get('input', '')
    if isinstance(value, str):
        return
    if not isinstance(value, list):
        refuse('unknown input')
    for item in value:
        if (not isinstance(item, dict) or item.get('type', 'message') != 'message'
                or item.get('role') not in ('user', 'assistant', 'system', 'developer')
                or 'content' not in item or set(item) - {'type', 'role', 'content'}):
            refuse('non-message or unknown input items')
        content(item['content'])


def _caller_gate():
    gate = holds.caller_nightly_gate()
    if gate is not None and not gate['allowed']:
        raise holds.NightlyGateClosed(gate)


def reserve(ceiling, body):
    """Return (state path, reservation UUID), or None when the guard is disabled."""
    _caller_gate()
    if owner.env('CONCURRENT_BUDGET') != '1':
        return None
    if owner.env('BUDGET_STRICT_TEXT') == '1':
        _strict_text(body)
    ceiling = _number(ceiling)
    ledger_val = owner.env('LEDGER')
    if not ledger_val:
        raise KeyError('WARY_LEDGER')
    dollars_val = owner.env('BUDGET_DOLLARS')
    if dollars_val is None:
        raise KeyError('WARY_BUDGET_DOLLARS')
    calls_val = owner.env('BUDGET_CALLS')
    if calls_val is None:
        raise KeyError('WARY_BUDGET_CALLS')
    ledger = Path(ledger_val).resolve()
    limits = dict(dollars=_number(dollars_val), calls=int(calls_val))
    if limits['calls'] < 1:
        raise ValueError('Call cap must be positive')
    path = ledger.with_suffix(ledger.suffix + '.reservations.json')
    wait_seconds = _number(owner.env('BUDGET_SETTLE_WAIT_SECONDS', '0'))
    deadline = time.monotonic() + remaining_wait(wait_seconds)
    while True:
        _caller_gate()
        token = _try_reserve(ceiling, body, ledger, limits, path, deadline)
        if token is not None:
            return token
        time.sleep(min(1, max(0, deadline - time.monotonic())))


def _try_reserve(ceiling, body, ledger, limits, path, deadline):
    with locked(path.with_suffix(path.suffix + '.lock')):
        _caller_gate()
        until = owner.env('BUDGET_UNTIL')
        if until:
            try:
                boundary = datetime.fromisoformat(until.replace('Z', '+00:00'))
                if boundary.tzinfo is None:
                    raise ValueError('missing timezone')
            except ValueError:
                raise SystemExit('budget: refused: invalid request-admission deadline') from None
            if datetime.now(timezone.utc) >= boundary:
                raise SystemExit('budget: refused: scheduled allowance date ended; resume with the next date allowance')
        if path.exists():
            state = json.loads(path.read_text(encoding='utf-8'))
            if state['ledger'] != str(ledger) or state['limits'] != limits:
                raise RuntimeError('Concurrent budget ledger/limits changed; explicit reconciliation required')
        else:
            raw = ledger.read_bytes() if ledger.exists() else b''
            rows = [json.loads(line) for line in raw.splitlines() if line.strip()]
            state = dict(version=1, ledger=str(ledger), limits=limits, initialized=_now(),
                         baseline=dict(dollars=sum(_number(r['dollars']) for r in rows), calls=len(rows),
                                       ledger_sha256=hashlib.sha256(raw).hexdigest()), reservations={})
        spent = state['baseline']['dollars'] + sum(r['dollars'] for r in state['reservations'].values())
        calls = state['baseline']['calls'] + sum(r['counts_call'] for r in state['reservations'].values())
        if calls >= limits['calls']:
            raise SystemExit(f"budget: refused before sending: concurrent call cap ({calls}/{limits['calls']})")
        if spent + ceiling > limits['dollars']:
            if time.monotonic() < deadline:
                live_ceiling = sum(r['dollars'] for r in state['reservations'].values()
                                   if r['status'] == 'reserved' and _alive(r.get('pid')))
                if live_ceiling and spent - live_ceiling + ceiling <= limits['dollars']:
                    return None
            raise SystemExit(f"budget: refused before sending: concurrent dollar cap (${spent:.6f} + "
                               f"${ceiling:.6f} > ${limits['dollars']:.6f})")
        rid = str(uuid.uuid4())
        state['reservations'][rid] = dict(status='reserved', dollars=ceiling, ceiling=ceiling,
                                          counts_call=1, created=_now(), pid=os.getpid(),
                                          model=body['model'], request_sha256=hashlib.sha256(
                                              json.dumps(body, sort_keys=True).encode()).hexdigest())
        _write(path, state)
        return str(path), rid


def settle(token, dollars=None, status='uncertain', counts_call=True, note=None):
    """Missing usage retains the ceiling; known uncharged attempts can release it."""
    if token is None:
        return
    path, rid = Path(token[0]), token[1]
    with locked(path.with_suffix(path.suffix + '.lock')):
        state = json.loads(path.read_text(encoding='utf-8'))
        row = state['reservations'][rid]
        amount = row['ceiling'] if dollars is None else _number(dollars)
        if row['status'] != 'reserved':
            if (row['status'], row['dollars'], row['counts_call']) != (status, amount, int(counts_call)):
                raise RuntimeError('Reservation already settled differently; reconciliation required')
            return
        row.update(status=status, dollars=amount, counts_call=int(counts_call), settled=_now())
        if note:
            row['note'] = note
        _write(path, state)


def _alive(pid):
    """Whether a process with this pid is running. (os.kill(pid, 0) would terminate it on Windows.)"""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == 'nt':
        import ctypes
        kernel = ctypes.windll.kernel32
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return kernel.GetLastError() == 5  # access denied: the process exists
        try:
            code = ctypes.c_ulong()
            return bool(kernel.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code))) and code.value == 259
        finally:
            kernel.CloseHandle(ctypes.c_void_p(handle))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def reconcile(ledger, *, by, why, alive=_alive):
    """Close open reservations whose recorded pid is no longer running (after a crash or kill). Each keeps its ceiling
    as dollars and its call, status 'uncertain' with a note: the request may have been served and billed. What was closed
    and why goes in `reconciliations`. A reused pid reads as running and stays open; stop that process or look by hand."""
    ledger = Path(ledger).resolve()
    path = ledger.with_suffix(ledger.suffix + '.reservations.json')
    if not by.strip() or not why.strip():
        raise SystemExit('reconcile needs --by and --why')
    with locked(path.with_suffix(path.suffix + '.lock')):
        state = json.loads(path.read_text(encoding='utf-8'))
        closed, running = [], []
        for rid, r in state['reservations'].items():
            if r['status'] != 'reserved':
                continue
            if alive(r.get('pid')):
                running.append(rid)
                continue
            r.update(status='uncertain', settled=_now(),
                     note=f"closed by reconcile: pid {r.get('pid')} no longer running; cost unknown, ceiling kept")
            closed.append(dict(reservation=rid, pid=r.get('pid'), created=r.get('created'), model=r.get('model'),
                               dollars=r['dollars']))
        if closed:
            state.setdefault('reconciliations', []).append(dict(at=_now(), kind='close_dead', by=by, why=why,
                                                                closed=closed, still_running=len(running)))
            _write(path, state)
        return dict(closed=closed, still_running=running)


def raise_limits(ledger, *, calls=None, dollars=None, by, why):
    """Raise the frozen limits after a budget stop, recorded in `reconciliations`. Refused while any reservation
    is open, and never lowers a limit."""
    ledger = Path(ledger).resolve()
    path = ledger.with_suffix(ledger.suffix + '.reservations.json')
    if not by.strip() or not why.strip():
        raise SystemExit('raise needs --by and --why')
    with locked(path.with_suffix(path.suffix + '.lock')):
        state = json.loads(path.read_text(encoding='utf-8'))
        old = dict(state['limits'])
        new = dict(dollars=_number(dollars) if dollars is not None else old['dollars'],
                   calls=int(calls) if calls is not None else old['calls'])
        if new['dollars'] < old['dollars'] or new['calls'] < old['calls']:
            raise SystemExit(f'raise refused: {new} would lower {old}')
        if new == old:
            raise SystemExit(f'raise refused: limits are already {old}')
        open_ = [rid for rid, r in state['reservations'].items() if r['status'] == 'reserved']
        if open_:
            raise SystemExit(f'raise refused: {len(open_)} reservation(s) still open; stop the run, then run "concurrent_budget.py reconcile" '
                             f'to close those of dead processes')
        rows = state['reservations'].values()
        state['limits'] = new
        state.setdefault('reconciliations', []).append(dict(
            at=_now(), by=by, old_limits=old, new_limits=new,
            reserved_calls=state['baseline']['calls'] + sum(r['counts_call'] for r in rows),
            reserved_dollars=round(state['baseline']['dollars'] + sum(r['dollars'] for r in rows), 6),
            open_reservations=0, why=why))
        _write(path, state)
        return new


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest='command', required=True)
    up = sub.add_parser('raise')
    up.add_argument('--ledger', required=True)
    up.add_argument('--calls', type=int)
    up.add_argument('--dollars', type=float)
    up.add_argument('--by', required=True)
    up.add_argument('--why', required=True)
    rc = sub.add_parser('reconcile')
    rc.add_argument('--ledger', required=True)
    rc.add_argument('--by', required=True)
    rc.add_argument('--why', required=True)
    args = ap.parse_args()
    if args.command == 'reconcile':
        print(json.dumps(dict(status='reconciled', **reconcile(args.ledger, by=args.by, why=args.why))))
        raise SystemExit(0)
    print(json.dumps(dict(status='raised', limits=raise_limits(args.ledger, calls=args.calls, dollars=args.dollars,
                                                              by=args.by, why=args.why))))
