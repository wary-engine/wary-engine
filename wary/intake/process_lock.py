"""Short cross-process file lock and atomic file writers. Lock files are permanent; never unlink them."""
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import os
import threading
import time
from uuid import uuid4

_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, threading.Lock] = {}
_WAIT_DEADLINE = ContextVar('wary_lock_wait_deadline', default=None)


def _canonical_lock_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _path_lock(key: str) -> threading.Lock:
    with _LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[key] = lock
        return lock


def remaining_wait(default):
    deadline = _WAIT_DEADLINE.get()
    return default if deadline is None else min(default, max(0.0, deadline - time.monotonic()))


@contextmanager
def wait_deadline(seconds):
    """Bound nested lock waits to one interactive request's remaining time."""
    token = _WAIT_DEADLINE.set(time.monotonic() + remaining_wait(max(0.0, seconds)))
    try:
        yield
    finally:
        _WAIT_DEADLINE.reset(token)


def relation_log_lock(log: Path):
    """The shared journal's lock. When both are needed, acquire the group writer lock first."""
    return locked(log.with_suffix('.jsonl.lock'))


def atomic_write_bytes(path: Path | str, data: bytes) -> None:
    """Atomically replace `path` with `data` using a unique temp file, fsync, and Windows retry."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f'.{target.name}.{os.getpid()}.{uuid4().hex[:8]}.tmp')
    try:
        with tmp.open('wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(6):
            try:
                os.replace(tmp, target)
                return
            except PermissionError:
                if os.name != 'nt' or attempt == 5:
                    raise
                time.sleep(0.05 * (attempt + 1))
    finally:
        tmp.unlink(missing_ok=True)


def atomic_write_text(path: Path | str, text: str, *, encoding: str = 'utf-8') -> None:
    """Atomically replace `path` with UTF-8 text using a unique temp file, fsync, and Windows retry."""
    atomic_write_bytes(path, text.encode(encoding))


@contextmanager
def locked(path, timeout=60):
    """Lock byte zero of an explicit lock-file path, never the replaced data file.

    Uses a per-canonical-path thread lock so unrelated lock files never serialize
    each other while preserving non-reentrant mutual exclusion on the same lock path.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    key = _canonical_lock_key(path)
    deadline = time.monotonic() + remaining_wait(timeout)
    thread_lock = _path_lock(key)
    wait_budget = max(0.0, deadline - time.monotonic())
    if not thread_lock.acquire(timeout=wait_budget):
        raise TimeoutError(f'Timed out acquiring {path}')
    try:
        with path.open('a+b') as stream:
            stream.seek(0, os.SEEK_END)
            if not stream.tell():
                stream.write(b'0')
                stream.flush()
            while True:
                try:
                    stream.seek(0)
                    if os.name == 'nt':
                        import msvcrt
                        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f'Timed out acquiring {path}')
                    time.sleep(min(0.05, max(0, deadline - time.monotonic())))
            try:
                yield
            finally:
                stream.seek(0)
                if os.name == 'nt':
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    finally:
        thread_lock.release()
