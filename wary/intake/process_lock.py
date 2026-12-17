"""Short cross-process file lock. Lock files are permanent; never unlink them."""
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import os
import threading
import time

_THREAD_LOCK = threading.RLock()
_WAIT_DEADLINE = ContextVar('wary_lock_wait_deadline', default=None)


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


@contextmanager
def locked(path, timeout=60):
    """Lock byte zero of an explicit lock-file path, never the replaced data file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + remaining_wait(timeout)
    if not _THREAD_LOCK.acquire(timeout=max(0.0, deadline - time.monotonic())):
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
        _THREAD_LOCK.release()
