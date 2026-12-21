"""Bulkhead resource-pool and priority admission control for local compute.

Every local-model or local-embedding path acquires admission through
`inference_owner(url, label, ...)` (or `owner(label, ...)` directly for
non-HTTP card operations). Hardware concurrency is configured per endpoint
in `config/wary.yaml` (`llm.providers.<name>.admission` or `admission.pools.<pool>`):

  - `mode: none`      — cloud APIs, LAN servers, or self-queueing local runtimes
                        (Ollama, vLLM, LM Studio) that need no client-side lock
  - `mode: exclusive` — one holder at a time per named resource pool (default for
                        single-GPU loopback endpoints; multi-GPU hosts assign distinct
                        pool names such as `gpu0` and `gpu1`)
  - `mode: lanes`     — named co-resident lanes on one pool (e.g. `batch`, `hook`,
                        `extract`) overlapping via shared admission + per-lane locks
  - `mode: gateway`   — a loopback slot-scheduling proxy owns the underlying lane

Each pool lock is held by an operating-system byte-range lock (`msvcrt.locking` /
`fcntl.flock`), so a crashed holder never leaves a stale lock file. Per-pool
in-process thread locks and per-pool thread-local reentrancy keep distinct pools
(e.g. multi-GPU cards) from artificially serializing inside one process.
"""
from __future__ import annotations

from collections.abc import Callable
import contextlib
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import threading
import time
import uuid

if not __package__:
    import sys as _sys
    from pathlib import Path as _Path
    _pkg_parent = str(_Path(__file__).resolve().parents[2])
    if _pkg_parent not in _sys.path:
        _sys.path.insert(0, _pkg_parent)
from wary.intake import owner as _owner_cfg

ROOT = _owner_cfg.ROOT
LOCK = Path(_owner_cfg.env('GPU_LOCK') or (ROOT / 'data/state/gpu-eval.lock'))
TOKEN = 'WARY_GPU_LEASE'          # set by child_env for a child started under a held lease
POOL_TOKEN = 'WARY_GPU_LEASE_POOL'  # set by child_env when a non-default named pool is held
WAIT = 'WARY_GPU_WAIT'            # seconds owner() waits by default (0: refuse when busy)
LEASES = 'gpu-leases.jsonl'      # beside the lock: one line per lease ended, so who held the card when can be read back
YIELD_MARKER = 'gpu-yield.requested'  # beside the lock: cooperative owner yield request with finite TTL
POLL = 0.25                       # seconds between attempts while waiting (the hook judge waits seconds)
MAX_BATCH_YIELD = 5.0             # default max time a batch yields an available lease to queued interactive calls
SPOT = 1 << 30                    # the locked byte, past the owner line, so the line stays readable while locked

_SLUG_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,31}$')
_RESERVED_LOCK_SUFFIXES = frozenset({'admission', 'waiters', 'pending', 'tmp', 'jsonl', 'requested', 'lock', 'foreground'})

_THREAD_GUARD = threading.Lock()
_POOL_THREADS: dict[str, threading.Lock] = {}
_STATE = threading.local()        # per-pool reentrancy cells for the holding thread
_HELD = dict(token=None)          # last active exclusive token (diagnostic compatibility)


class Busy(RuntimeError):
    """Another owner held the GPU for the whole wait."""


def _validate_slug(name: str, *, kind: str = 'GPU resource') -> str:
    cleaned = str(name or '').strip().lower()
    if not _SLUG_RE.fullmatch(cleaned) or cleaned in _RESERVED_LOCK_SUFFIXES:
        raise ValueError(f'Unknown {kind}: {name!r}')
    return cleaned


def _normalize_pool(pool: str | None) -> str:
    if pool is None:
        return 'default'
    cleaned = str(pool).strip().lower()
    if not cleaned or cleaned == 'default':
        return 'default'
    return _validate_slug(cleaned, kind='GPU pool')


def _lock_key(lock: Path) -> str:
    return os.path.normcase(os.path.abspath(str(lock)))


def _pool_thread(lock: Path) -> threading.Lock:
    key = _lock_key(lock)
    with _THREAD_GUARD:
        mtx = _POOL_THREADS.get(key)
        if mtx is None:
            mtx = threading.Lock()
            _POOL_THREADS[key] = mtx
        return mtx


def _thread_cells() -> dict[str, dict]:
    cells = getattr(_STATE, 'cells', None)
    if cells is None:
        cells = {}
        _STATE.cells = cells
    return cells


def _max_batch_yield() -> float:
    raw = _owner_cfg.env('GPU_MAX_BATCH_YIELD')
    if raw is not None and raw.strip():
        try:
            val = float(raw)
            if math.isfinite(val) and val >= 0.0:
                return val
        except ValueError:
            pass
    return MAX_BATCH_YIELD


def _try_lock(stream) -> bool:
    stream.seek(SPOT)
    try:
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock(stream) -> None:
    stream.seek(SPOT)
    if os.name == 'nt':
        import msvcrt
        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _lock_file(lock_path: Path | str | None = None) -> Path:
    return Path(lock_path) if lock_path is not None else LOCK


def pool_lock_path(pool: str | None = None, *, lock_path: Path | str | None = None) -> Path:
    """Resolve the OS lock file path for a named resource pool (bulkhead)."""
    base = _lock_file(lock_path)
    norm = _normalize_pool(pool)
    if norm == 'default':
        return base
    suffix = base.suffix or '.lock'
    return base.with_name(f'{base.stem}-pool-{norm}{suffix}')


def _label(lock_path: Path | str | None = None) -> dict:
    try:
        return json.loads(_lock_file(lock_path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def _inherited_token() -> str | None:
    return _owner_cfg.env('GPU_LEASE')


def _resource_path(resource: str, *, lock_path: Path | str | None = None) -> Path:
    slug = _validate_slug(resource, kind='GPU co-resident resource')
    base = _lock_file(lock_path)
    return base.with_name(base.name + '.' + slug)


def inference_owner(url, label, *, model=None, provider=None, **options):
    """Route local or remote inference through the endpoint's configured admission policy.

    - Shared gateway route or `mode: gateway` / `mode: none`: lock-free (`nullcontext()`).
    - `mode: lanes`: acquire the configured named lane on the endpoint's resource pool.
    - `mode: exclusive` on a named pool (e.g. `gpu0` / `gpu1`): exclusive lease on that pool only.
    - Default loopback (`mode: exclusive`, `pool: default`): preserves `WARY_GPU_CORESIDENT=1`
      and resident hook-lane behavior while remaining exclusive on single-GPU desktops.
    """
    from contextlib import nullcontext
    from wary.extract.shared_gateway import hook_route, shared_route

    if shared_route(url):
        return nullcontext()
    adm = _owner_cfg.endpoint_admission(url, provider=provider, model=model)
    mode = adm['mode']
    if mode in ('none', 'gateway'):
        return nullcontext()
    if mode == 'lanes':
        eff_lane = options.pop('resource', None) or adm['lane'] or ('hook' if hook_route(url) else 'default')
        eff_pool = options.pop('pool', None) or adm['pool']
        return owner(label, resource=eff_lane, pool=eff_pool, allow_lanes=True, **options)
    eff_pool = options.pop('pool', None)
    if eff_pool is None and adm['pool'] != 'default':
        eff_pool = adm['pool']
    if eff_pool is None and options.get('resource') is None and co_resident_enabled() and hook_route(url):
        return owner(label, resource='hook', **options)
    return owner(label, pool=eff_pool, **options)


def co_resident_enabled() -> bool:
    from wary.extract.shared_gateway import shared_enabled
    return _owner_cfg.env('GPU_CORESIDENT') == '1' or shared_enabled()


def _live_pid(pid) -> bool:
    # Keep the ordinary uncontended acquisition independent of the budget ledger's imports.
    from wary.extract.concurrent_budget import _alive
    return _alive(pid)


def _inherited(*, pool: str | None = None, lock_path: Path | str | None = None, resource: str | None = None) -> bool:
    """A parent passed its lease for this pool and still holds it: token matches label and lock is live.

    An inherited exclusive lease (no `GPU_LEASE_RESOURCE`) satisfies exclusive and lane requests on the pool.
    An inherited shared-lane lease (`GPU_LEASE_RESOURCE=<lane>`) satisfies its own lane and delegated default
    child requests (`resource=None`), never a different shared lane.
    """
    token = _inherited_token()
    if not token:
        return False
    raw_env_pool = _owner_cfg.env('GPU_LEASE_POOL')
    try:
        inherited_pool = _normalize_pool(raw_env_pool)
        target_pool = inherited_pool if pool is None else _normalize_pool(pool)
    except ValueError:
        return False
    if pool is not None and target_pool != inherited_pool:
        return False
    base = pool_lock_path(target_pool, lock_path=lock_path)
    inherited_resource = (_owner_cfg.env('GPU_LEASE_RESOURCE') or '').strip() or None
    if resource is not None and inherited_resource is not None and inherited_resource != resource:
        return False
    try:
        path = _resource_path(inherited_resource, lock_path=base) if inherited_resource else base
    except ValueError:
        return False
    if _label(path).get('token') != token:
        return False
    with path.open('a+b') as probe:
        if _try_lock(probe):  # the parent no longer holds it: the token is stale
            _unlock(probe)
            return False
    current = _label(path)
    return current.get('token') == token and _live_pid(current.get('pid'))


def _log(**row) -> None:
    """Who held the card, from when to when, after how long a wait: one appended line per lease, never fatal."""
    try:
        with LOCK.with_name(LEASES).open('a', encoding='utf-8') as f:
            f.write(json.dumps(row) + '\n')
    except OSError:
        pass


def _probe_lock_file(lock: Path) -> dict | None:
    if not lock.exists():
        return None
    with lock.open('a+b') as probe:
        if _try_lock(probe):
            _unlock(probe)
            return None
    return _holder_row(lock)


def _iter_lane_files(lock: Path) -> list[tuple[str, Path]]:
    """Discover active lane lock files beside `lock`, ordered with legacy lanes first."""
    if '.lock.' in lock.name:
        return []
    prefix = lock.name + '.'
    found: dict[str, Path] = {}
    try:
        if lock.parent.is_dir():
            for entry in lock.parent.iterdir():
                if not entry.is_file() or not entry.name.startswith(prefix):
                    continue
                suffix = entry.name[len(prefix):]
                if '.' in suffix or suffix in _RESERVED_LOCK_SUFFIXES:
                    continue
                if _SLUG_RE.fullmatch(suffix):
                    found[suffix] = entry
    except OSError:
        pass
    ordered: list[tuple[str, Path]] = []
    for preferred in ('extract', 'batch', 'hook'):
        if preferred in found:
            ordered.append((preferred, found.pop(preferred)))
    for key in sorted(found):
        ordered.append((key, found[key]))
    return ordered


def holders(*, pool: str | None = None, lock_path: Path | str | None = None) -> list[dict]:
    """Return all currently active lease holders on `pool` (exclusive lock plus any active lanes)."""
    norm_pool = _normalize_pool(pool)
    lock = pool_lock_path(norm_pool, lock_path=lock_path)
    lock.parent.mkdir(parents=True, exist_ok=True)
    active: list[dict] = []
    info = _probe_lock_file(lock)
    if info is not None:
        if norm_pool != 'default':
            info = dict(info, pool=norm_pool)
        active.append(info)
    for resource, lane in _iter_lane_files(lock):
        lane_info = _probe_lock_file(lane)
        if lane_info is not None:
            row = dict(lane_info, resource=resource)
            if norm_pool != 'default':
                row['pool'] = norm_pool
            active.append(row)
    return active


def _holder_row(lock: Path) -> dict:
    said = _label(lock)
    pid = said.get('pid')
    since = said.get('since')
    elapsed_seconds = None
    if isinstance(since, str) and since:
        try:
            dt = datetime.fromisoformat(since)
            now = datetime.now(dt.tzinfo) if dt.tzinfo is not None else datetime.now()
            elapsed_seconds = round(max(0.0, (now - dt).total_seconds()), 2)
        except ValueError:
            elapsed_seconds = None
    return {
        'owner': said.get('owner', 'unknown'),
        'pid': pid,
        'token': said.get('token'),
        'since': since,
        'pid_alive': _live_pid(pid) if isinstance(pid, int) else False,
        'elapsed_seconds': elapsed_seconds,
    }


def holder_info(*, pool: str | None = None, lock_path: Path | str | None = None) -> dict | None:
    """Structured metadata for whoever holds the pool now, or None when it is free.

    Reuses the exact OS byte-range probe and label reader without duplicating lock mechanics.
    """
    norm_pool = _normalize_pool(pool)
    lock = pool_lock_path(norm_pool, lock_path=lock_path)
    lock.parent.mkdir(parents=True, exist_ok=True)
    info = _probe_lock_file(lock)
    if info is not None:
        return dict(info, pool=norm_pool) if norm_pool != 'default' else info
    for resource, lane in _iter_lane_files(lock):
        lane_info = _probe_lock_file(lane)
        if lane_info is not None:
            row = dict(lane_info, resource=resource)
            if norm_pool != 'default':
                row['pool'] = norm_pool
            return row
    return None


def blocking_holder_info(
    resource: str | None = None,
    *,
    pool: str | None = None,
    lock_path: Path | str | None = None,
    allow_lanes: bool = False,
) -> dict | None:
    """Return the holder that would actually block acquisition of `resource` on `pool`, or None if unblocked."""
    norm_pool = _normalize_pool(pool)
    if resource is None or not (allow_lanes or co_resident_enabled()):
        return holder_info(pool=norm_pool, lock_path=lock_path)
    lock = pool_lock_path(norm_pool, lock_path=lock_path)
    slug = _validate_slug(resource, kind='GPU co-resident resource')
    lock.parent.mkdir(parents=True, exist_ok=True)
    info = _probe_lock_file(lock)
    if info is not None:
        return dict(info, pool=norm_pool) if norm_pool != 'default' else info
    lane = _resource_path(slug, lock_path=lock)
    lane_info = _probe_lock_file(lane)
    if lane_info is not None:
        row = dict(lane_info, resource=slug)
        if norm_pool != 'default':
            row['pool'] = norm_pool
        return row
    return None


def _format_holder(info: dict | None) -> str | None:
    if info is None:
        return None
    return f"{info.get('owner', 'unknown')} (pid {info.get('pid')}, since {info.get('since')})"


def blocking_holder(
    resource: str | None = None,
    *,
    pool: str | None = None,
    allow_lanes: bool = False,
) -> str | None:
    """Formatted string for whoever would block `resource` on `pool`, or None when that lane is free."""
    return _format_holder(blocking_holder_info(resource, pool=pool, allow_lanes=allow_lanes))


def holder(*, pool: str | None = None) -> str | None:
    """Who holds the pool now, for a refusal or a report; None when it is free. Looking is not owning: a caller that
    is about to use the card calls owner()."""
    return _format_holder(holder_info(pool=pool))


def yield_marker_path(*, pool: str | None = None, lock_path: Path | str | None = None) -> Path:
    """Path to the shared cooperative yield marker beside the active GPU lock."""
    return pool_lock_path(pool, lock_path=lock_path).with_name(YIELD_MARKER)


def request_yield(
    reason: str,
    *,
    requested_by: str = 'owner',
    target: str = 'all',
    ttl_seconds: float = 300.0,
    lock_path: Path | str | None = None,
) -> dict:
    """Write a TTL-bounded cooperative yield marker beside the GPU lock."""
    ttl = float(ttl_seconds)
    if not math.isfinite(ttl) or ttl < 0.0:
        raise ValueError(f'ttl_seconds must be finite and nonnegative, got {ttl_seconds!r}')
    marker = yield_marker_path(lock_path=lock_path)
    marker.parent.mkdir(parents=True, exist_ok=True)
    now_epoch = time.time()
    expires_epoch = now_epoch + ttl
    payload = {
        'request_id': uuid.uuid4().hex,
        'reason': (reason or 'Owner requested GPU yield').strip(),
        'requested_by': (requested_by or 'owner').strip(),
        'target': (target or 'all').strip().lower() or 'all',
        'pid': os.getpid(),
        'requested_at': datetime.fromtimestamp(now_epoch, tz=timezone.utc).isoformat(),
        'requested_epoch': now_epoch,
        'ttl_seconds': ttl,
        'expires_at': datetime.fromtimestamp(expires_epoch, tz=timezone.utc).isoformat(),
        'expires_epoch': expires_epoch,
    }
    encoded = json.dumps(payload, ensure_ascii=False, indent=2)
    temp = marker.with_name(f'{marker.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp')
    try:
        temp.write_text(encoded, encoding='utf-8')
        temp.replace(marker)
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
    return dict(payload, marker_path=str(marker))


def clear_yield_request(*, lock_path: Path | str | None = None) -> bool:
    """Remove any cooperative yield marker beside the GPU lock; returns True if one existed."""
    marker = yield_marker_path(lock_path=lock_path)
    if not marker.exists():
        return False
    try:
        marker.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def active_yield_request(*, target: str | None = None, lock_path: Path | str | None = None) -> dict | None:
    """Return the active cooperative yield request if unexpired and matching `target`, else None.

    Expired or corrupt markers are cleaned up automatically so stale files never poison future runs.
    """
    marker = yield_marker_path(lock_path=lock_path)
    if not marker.is_file():
        return None
    try:
        raw = marker.read_text(encoding='utf-8-sig')
    except OSError:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        clear_yield_request(lock_path=lock_path)
        return None
    if not isinstance(data, dict):
        clear_yield_request(lock_path=lock_path)
        return None
    now_epoch = time.time()
    expires_epoch = data.get('expires_epoch')
    if not isinstance(expires_epoch, (int, float)) or not math.isfinite(float(expires_epoch)):
        expires_at = data.get('expires_at')
        if isinstance(expires_at, str) and expires_at:
            try:
                expires_epoch = datetime.fromisoformat(expires_at).timestamp()
            except ValueError:
                expires_epoch = None
        if expires_epoch is None:
            req_epoch = data.get('requested_epoch')
            ttl = data.get('ttl_seconds')
            if isinstance(req_epoch, (int, float)) and isinstance(ttl, (int, float)):
                expires_epoch = float(req_epoch) + float(ttl)
    if not isinstance(expires_epoch, (int, float)) or now_epoch >= float(expires_epoch):
        clear_yield_request(lock_path=lock_path)
        return None
    req_target = str(data.get('target') or 'all').strip().lower() or 'all'
    if target is not None:
        wanted = target.strip().lower()
        if wanted and wanted != 'all' and req_target != 'all' and req_target != wanted:
            return None
    out = dict(data)
    out['target'] = req_target
    out['remaining_seconds'] = round(max(0.0, float(expires_epoch) - now_epoch), 2)
    out['marker_path'] = str(marker)
    return out


def _waiters(lock: Path | None = None) -> Path:
    base = _lock_file(lock)
    return base.with_name(base.name + '.waiters')


def _foreground_dir(lock: Path | None = None) -> Path:
    base = _lock_file(lock)
    return base.with_name(base.name + '.foreground')


@contextlib.contextmanager
def foreground_intent(
    who: str,
    *,
    pool: str | None = None,
    ttl_seconds: float = 120.0,
    lock_path: Path | str | None = None,
):
    """Signal live interactive foreground GPU traffic via a PID-scoped TTL marker.

    Background jobs and isolated benchmarks poll `foreground_active()` /
    `wait_for_foreground_clear()` and cooperatively yield while any live foreground
    marker is present. Crashed processes self-expire via PID liveness and TTL checks.
    """
    ttl = float(ttl_seconds)
    if not math.isfinite(ttl) or ttl <= 0.0:
        raise ValueError(f'ttl_seconds must be finite and positive, got {ttl_seconds!r}')
    lock = pool_lock_path(pool, lock_path=lock_path)
    directory = _foreground_dir(lock)
    marker: Path | None = None
    try:
        directory.mkdir(parents=True, exist_ok=True)
        now_ns = time.time_ns()
        expires_ns = now_ns + int(ttl * 1_000_000_000)
        now_epoch = time.time()
        payload = {
            'owner': (who or 'foreground').strip(),
            'pid': os.getpid(),
            'since': datetime.fromtimestamp(now_epoch, tz=timezone.utc).isoformat(),
            'expires_epoch': now_epoch + ttl,
        }
        marker = directory / f'{os.getpid()}-{expires_ns}-{uuid.uuid4().hex}.active'
        marker.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
    except OSError:
        marker = None
    try:
        yield str(marker) if marker is not None else None
    finally:
        if marker is not None:
            _remove_waiter(marker)


def foreground_active(
    *,
    pool: str | None = None,
    lock_path: Path | str | None = None,
) -> list[dict]:
    """Return unexpired, live-PID interactive foreground markers on `pool`, purging stale ones."""
    lock = pool_lock_path(pool, lock_path=lock_path)
    directory = _foreground_dir(lock)
    if not directory.is_dir():
        return []
    now_ns = time.time_ns()
    now_epoch = time.time()
    active: list[dict] = []
    for marker in sorted(directory.glob('*.active')):
        try:
            pid_s, expiry_s, _ = marker.stem.split('-', 2)
            pid = int(pid_s)
            expiry_ns = int(expiry_s)
        except ValueError:
            _remove_waiter(marker)
            continue
        if expiry_ns <= now_ns or not _live_pid(pid):
            _remove_waiter(marker)
            continue
        meta: dict = {}
        try:
            raw = json.loads(marker.read_text(encoding='utf-8'))
            if isinstance(raw, dict):
                meta = raw
        except (OSError, ValueError):
            meta = {}
        remaining = max(0.0, (expiry_ns - now_ns) / 1_000_000_000)
        active.append({
            'owner': meta.get('owner') or 'foreground',
            'pid': pid,
            'since': meta.get('since') or datetime.fromtimestamp(now_epoch, tz=timezone.utc).isoformat(),
            'remaining_seconds': round(remaining, 2),
            'marker_path': str(marker),
        })
    return active


def wait_for_foreground_clear(
    *,
    pool: str | None = None,
    max_wait: float = 30.0,
    poll: float = POLL,
    target: str = 'benchmark',
    lock_path: Path | str | None = None,
) -> dict:
    """Cooperatively wait while live foreground hooks or matching yield requests are active."""
    cap = max(0.0, float(max_wait))
    step = max(0.01, float(poll))
    eff_lock = pool_lock_path(pool, lock_path=lock_path)
    start = time.monotonic()
    deadline = start + cap
    last_reason: str | None = None
    while True:
        fg = foreground_active(lock_path=eff_lock)
        yld = active_yield_request(target=target, lock_path=eff_lock)
        if not fg and not yld:
            return {
                'waited_seconds': round(time.monotonic() - start, 3),
                'cleared': True,
                'reason': None,
            }
        last_reason = 'foreground_active' if fg else 'yield_requested'
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return {
                'waited_seconds': round(time.monotonic() - start, 3),
                'cleared': False,
                'reason': last_reason,
            }
        time.sleep(min(step, remaining))


def _register_waiter(remaining: float, *, lock: Path | None = None) -> Path:
    directory = _waiters(lock)
    directory.mkdir(parents=True, exist_ok=True)
    # All metadata is in the name so another process cannot see a partially written marker.
    # Cap non-finite waits (e.g. wait=float('inf')) at a bounded TTL; live-PID checks govern cleanup.
    bounded = min(float(remaining), 86_400.0) if math.isfinite(remaining) else 86_400.0
    expires = time.time_ns() + int(max(0.0, bounded) * 1_000_000_000)
    marker = directory / f'{os.getpid()}-{expires}-{uuid.uuid4().hex}.pending'
    marker.touch(exist_ok=False)
    return marker


def _remove_waiter(marker: Path) -> None:
    try:
        marker.unlink(missing_ok=True)
    except PermissionError:  # transient Windows file-sharing conflict; the deadline still retires it
        pass


def priority_waiting(*, pool: str | None = None, lock_path: Path | str | None = None) -> bool:
    """Whether a live priority caller is waiting for the exclusive lease on `pool`."""
    lock = pool_lock_path(pool, lock_path=lock_path)
    now = time.time_ns()
    for marker in _waiters(lock).glob('*.pending'):
        try:
            pid, expiry, _ = marker.stem.split('-', 2)
            if int(expiry) > now and _live_pid(int(pid)):
                return True
        except ValueError:
            pass
        _remove_waiter(marker)
    return False


@contextlib.contextmanager
def _try_lease(stream, lock: Path):
    """Try both locks without holding either across a sleep, including waits by sibling threads."""
    from .gpu_admission import admitted
    with contextlib.ExitStack() as gates:
        try:
            gates.enter_context(admitted(lock.with_name(lock.name + '.admission'), shared=False,
                                         deadline=time.monotonic()))
        except TimeoutError:
            yield False
            return
        with _try_exclusive_lease(stream, lock) as acquired:
            yield acquired


@contextlib.contextmanager
def _try_exclusive_lease(stream, lock: Path):
    thread_lock = _pool_thread(lock)
    if not thread_lock.acquire(blocking=False):
        yield False
        return
    try:
        acquired = _try_lock(stream)
        try:
            yield acquired
        finally:
            if acquired:
                _unlock(stream)
    finally:
        thread_lock.release()


@contextlib.contextmanager
def _acquire(stream, who, wait, asked, priority, check_wait, *, lock: Path, pool: str):
    deadline = time.monotonic() + wait
    yield_until = None
    marker = None
    batch_yield = _max_batch_yield()
    try:
        while True:
            if check_wait is not None:
                check_wait()
            with _try_lease(stream, lock) as held:
                if held:
                    now = time.monotonic()
                    if priority or (yield_until is not None and now >= yield_until) or not priority_waiting(lock_path=lock):
                        if marker is not None:
                            _remove_waiter(marker)
                            marker = None
                        yield
                        return
                    if yield_until is None:
                        yield_until = now + batch_yield
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                current = _format_holder(holder_info(lock_path=lock)) or (
                    'interactive waiter' if held else 'released just now'
                )
                extra = {'pool': pool} if pool != 'default' else {}
                _log(owner=who, pid=os.getpid(), refused=asked.isoformat(), waited=wait, holder=current, **extra)
                raise Busy(f'GPU in use: {current}; waited {wait:g} s')
            if priority and marker is None:
                marker = _register_waiter(remaining, lock=lock)
            time.sleep(min(POLL, remaining))
    finally:
        if marker is not None:
            _remove_waiter(marker)


@contextlib.contextmanager
def owner(
    who: str,
    wait: float | None = None,
    *,
    priority: bool = False,
    check_wait: Callable[[], None] | None = None,
    resource: str | None = None,
    pool: str | None = None,
    allow_lanes: bool = False,
):
    """Acquire exclusive or lane-scoped ownership of a named GPU resource pool.

    By default (`pool='default'`, `resource=None`) acquires exclusive ownership of
    the default machine lock. Pass `pool='<name>'` for bulkhead isolation across
    independent hardware (e.g. `gpu0` vs `gpu1`), or `resource='<lane>'` with
    `allow_lanes=True` (or `WARY_GPU_CORESIDENT=1`) for co-resident lanes.
    """
    from .gpu_admission import admitted

    norm_pool = _normalize_pool(pool)
    lock = pool_lock_path(norm_pool)
    key = _lock_key(lock)
    cells = _thread_cells()
    cell = cells.get(key)
    if resource is not None:
        resource = _validate_slug(resource, kind='GPU co-resident resource')
    shared = resource is not None and (allow_lanes or co_resident_enabled())
    held_active = cell is not None and cell['depth'] > 0
    held_resource = cell.get('resource') if held_active else None
    if not shared:
        if held_active:
            if held_resource is not None:
                raise Busy(
                    f'Cannot acquire exclusive GPU lease on pool {norm_pool!r} while thread holds shared lane {held_resource!r}'
                )
            with _exclusive_owner(who, wait, priority=priority, check_wait=check_wait, pool=norm_pool, lock=lock) as token:
                yield token
            return
        # Preserve the existing priority queue, delegated child-lease inheritance, and cooperative handoff semantics.
        with _exclusive_owner(who, wait, priority=priority, check_wait=check_wait, pool=norm_pool, lock=lock) as token:
            yield token
        return

    # Shared lane request: an already-held exclusive lease or same-lane lease satisfies it.
    if held_active and (held_resource is None or held_resource == resource):
        cell['depth'] += 1
        try:
            yield cell['token']
        finally:
            cell['depth'] = max(0, cell['depth'] - 1)
        return
    if not held_active and _inherited(pool=norm_pool, resource=resource):
        with _exclusive_owner(who, wait, priority=priority, check_wait=check_wait, pool=norm_pool, lock=lock,
                              inherited_resource=resource) as token:
            yield token
        return

    wait = float(_owner_cfg.env('GPU_WAIT') or '0') if wait is None else wait
    deadline = time.monotonic() + wait
    waiter_marker = None
    if priority and wait > 0 and blocking_holder_info(resource, pool=norm_pool, allow_lanes=allow_lanes) is not None:
        waiter_marker = _register_waiter(wait, lock=lock)
    try:
        if not priority:
            yield_until = None
            batch_yield = _max_batch_yield()
            while priority_waiting(lock_path=lock):
                if check_wait is not None:
                    check_wait()
                now = time.monotonic()
                if yield_until is None:
                    yield_until = now + batch_yield
                if now >= yield_until:
                    break
                remaining = deadline - now
                if remaining <= 0:
                    raise Busy(f'GPU in use: priority waiter queued on pool {norm_pool!r}; waited {wait:g} s')
                time.sleep(min(POLL, remaining, max(0.0, yield_until - now)))
        with admitted(lock.with_name(lock.name + '.admission'), shared=True,
                      deadline=deadline, check_wait=check_wait):
            with admitted(_resource_path(resource, lock_path=lock), shared=False, deadline=deadline,
                          check_wait=check_wait) as stream:
                if waiter_marker is not None:
                    _remove_waiter(waiter_marker)
                    waiter_marker = None
                token = uuid.uuid4().hex
                start = datetime.now().astimezone()
                payload = dict(owner=who, pid=os.getpid(), token=token,
                               resource=resource, since=start.isoformat())
                if norm_pool != 'default':
                    payload['pool'] = norm_pool
                stream.seek(0)
                stream.truncate()
                stream.write(json.dumps(payload).encode())
                stream.flush()
                prev_cell = cells.get(key)
                cell = {'depth': 1, 'token': token, 'resource': resource, 'pool': norm_pool}
                cells[key] = cell
                try:
                    yield token
                finally:
                    cell['depth'] = 0
                    if cells.get(key) is cell:
                        if prev_cell is not None and prev_cell.get('depth', 0) > 0:
                            cells[key] = prev_cell
                        else:
                            cells.pop(key, None)
                    stream.seek(0)
                    stream.truncate()
                    stream.flush()
                    extra = {'pool': norm_pool} if norm_pool != 'default' else {}
                    _log(owner=who, resource=resource, token=token, pid=os.getpid(),
                         start=start.isoformat(), end=datetime.now().astimezone().isoformat(), **extra)
    except TimeoutError as exc:
        # Translate acquisition failures only; callers' own timeout errors must retain their type.
        if str(exc).startswith('GPU admission busy:'):
            raise Busy(str(exc)) from exc
        raise
    finally:
        if waiter_marker is not None:
            _remove_waiter(waiter_marker)


@contextlib.contextmanager
def _exclusive_owner(
    who: str,
    wait: float | None = None,
    *,
    priority: bool = False,
    check_wait: Callable[[], None] | None = None,
    pool: str = 'default',
    lock: Path | None = None,
    inherited_resource: str | None = None,
):
    """Hold a pool exclusively for the block. A queued caller can raise from check_wait to cancel acquisition."""
    lock = lock if lock is not None else pool_lock_path(pool)
    key = _lock_key(lock)
    cells = _thread_cells()
    cell = cells.get(key)
    if cell is not None and cell['depth'] > 0 and cell.get('resource') is None:  # this thread already holds exclusive pool
        cell['depth'] += 1
        try:
            yield cell['token']
        finally:
            cell['depth'] = max(0, cell['depth'] - 1)
        return
    if _inherited(pool=pool, resource=inherited_resource):
        inherited_token = _inherited_token()
        start = datetime.now().astimezone()
        cell = {
            'depth': 1,
            'token': inherited_token,
            'resource': (_owner_cfg.env('GPU_LEASE_RESOURCE') or '').strip() or None,
            'pool': pool,
        }
        cells[key] = cell
        try:
            yield inherited_token
        finally:
            cell['depth'] = 0
            cell['token'] = None
            if cells.get(key) is cell:
                cells.pop(key, None)
            extra = {'pool': pool} if pool != 'default' else {}
            _log(owner=who, pid=os.getpid(), inherited=inherited_token, start=start.isoformat(),
                 end=datetime.now().astimezone().isoformat(), **extra)
        return
    wait = float(_owner_cfg.env('GPU_WAIT') or '0') if wait is None else wait
    asked = datetime.now().astimezone()
    lock.parent.mkdir(parents=True, exist_ok=True)
    end = None
    try:
        with lock.open('a+b') as stream, _acquire(stream, who, wait, asked, priority, check_wait, lock=lock, pool=pool):
            token, start = uuid.uuid4().hex, datetime.now().astimezone()
            payload = dict(owner=who, pid=os.getpid(), token=token,
                           since=datetime.now().astimezone().isoformat(timespec='seconds'))
            if pool != 'default':
                payload['pool'] = pool
            stream.seek(0)
            stream.truncate()
            stream.write(json.dumps(payload).encode())
            stream.flush()
            if pool == 'default':
                _HELD.update(token=token, who=who)
            cell = {'depth': 1, 'token': token, 'pool': pool}
            cells[key] = cell
            try:
                yield token
            finally:
                cell['depth'] = 0
                cell['token'] = None
                if cells.get(key) is cell:
                    cells.pop(key, None)
                if pool == 'default':
                    _HELD.update(token=None, who=None)
                # Invalidate this token while still holding the OS lock. A successor may have that lock
                # briefly while inspecting the queue, before publishing a label of its own.
                stream.seek(0)
                stream.truncate()
                stream.flush()
                end = datetime.now().astimezone()
    finally:
        if end is not None:
            extra = {'pool': pool} if pool != 'default' else {}
            _log(owner=who, pid=os.getpid(), token=token, start=start.isoformat(), end=end.isoformat(),
                 waited=round((start - asked).total_seconds(), 2), **extra)


def child_env(env: dict, *, pool: str | None = None) -> dict:
    """The child's environment: with this thread's lease token while it holds the pool, so the child runs under it;
    without one otherwise, so a child started outside the lease acquires its own."""
    lease_keys = tuple(f'{p}GPU_LEASE' for p in _owner_cfg.env_prefixes())
    resource_keys = tuple(f'{p}GPU_LEASE_RESOURCE' for p in _owner_cfg.env_prefixes())
    pool_keys = tuple(f'{p}GPU_LEASE_POOL' for p in _owner_cfg.env_prefixes())
    out = {k: v for k, v in env.items() if k not in lease_keys + resource_keys + pool_keys}
    cells = _thread_cells()
    cell = None
    if pool is not None:
        candidate = cells.get(_lock_key(pool_lock_path(pool)))
        if candidate is not None and candidate['depth'] > 0:
            cell = candidate
    else:
        default_cell = cells.get(_lock_key(LOCK))
        if default_cell is not None and default_cell['depth'] > 0:
            cell = default_cell
        else:
            active = [c for c in cells.values() if c['depth'] > 0]
            if active:
                cell = active[-1]
    if cell is not None and cell['depth'] > 0:
        for k in lease_keys:
            out[k] = cell['token']
        if cell.get('resource'):
            for k in resource_keys:
                out[k] = cell['resource']
        if cell.get('pool') and cell['pool'] != 'default':
            for k in pool_keys:
                out[k] = cell['pool']
    return out
