"""OS-backed shared/exclusive admission for explicitly enabled GPU co-residence.

Shared users also take a named exclusive lane: one batch server and one hook
request may overlap. Other GPU owners take the exclusive gate. These are process
locks, released by the OS after a crash; they are not memory-capacity estimates.
"""
from contextlib import contextmanager
import os
import time


def _lock(stream, shared):
    if os.name != 'nt':
        import fcntl
        try:
            fcntl.flock(stream, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
    import ctypes
    from ctypes import wintypes
    import msvcrt

    class Overlapped(ctypes.Structure):
        _fields_ = [('Internal', ctypes.c_size_t), ('InternalHigh', ctypes.c_size_t),
                    ('Offset', wintypes.DWORD), ('OffsetHigh', wintypes.DWORD),
                    ('hEvent', wintypes.HANDLE)]

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    lock = kernel.LockFileEx
    lock.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
                     wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(Overlapped)]
    lock.restype = wintypes.BOOL
    overlap = Overlapped(Offset=1 << 30)
    if lock(msvcrt.get_osfhandle(stream.fileno()), 1 | (0 if shared else 2), 0, 1, 0,
            ctypes.byref(overlap)):
        return True
    error = ctypes.get_last_error()
    if error == 33:  # ERROR_LOCK_VIOLATION
        return False
    raise ctypes.WinError(error)


@contextmanager
def admitted(path, *, shared, deadline, check_wait=None):
    """Use one caller deadline across gate/lane acquisition; closing unlocks."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as stream:
        while True:
            if check_wait is not None:
                check_wait()
            if _lock(stream, shared):
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f'GPU admission busy: {path.name}')
            time.sleep(min(0.05, remaining))
        yield stream
