"""Cross-platform exclusive and shared file locks (flock on POSIX, LockFileEx on Windows).

On Windows, locks a single byte at offset 2**62 (OffsetHigh = 0x40000000) so mandatory
byte-range locking never blocks reads or writes to real file content at offset 0.
Handles opened via locked_path are marked non-inheritable. Each handle also locks bytes of its own (see
_own_byte), the record of what that handle holds.

A lock descriptor must not be duplicated (os.dup): on Windows a lock belongs to the file object, so a duplicate keeps
it after the original closes, and a later open that is given the same handle value would take it for its own. flock
treats a second open as another holder; no product code duplicates a lock descriptor.
"""
from __future__ import annotations

import errno
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import IO, Protocol

from cairnmind.pal.private_files import open_no_follow


class _HasFileno(Protocol):
    def fileno(self) -> int: ...

IS_WINDOWS = sys.platform == "win32"

if sys.platform != "win32":
    import fcntl

    def _lock_exclusive_fd(fd: int, *, blocking: bool) -> None:
        flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
        fcntl.flock(fd, flags)

    def _lock_shared_fd(fd: int, *, blocking: bool) -> None:
        flags = fcntl.LOCK_SH | (0 if blocking else fcntl.LOCK_NB)
        fcntl.flock(fd, flags)

    def _unlock_fd(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)

    def _probe_exclusive_lock_fd(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        with suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        return False
else:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _LOCKFILE_FAIL_IMMEDIATELY = 0x00000001
    _LOCKFILE_EXCLUSIVE_LOCK = 0x00000002
    _ERROR_LOCK_VIOLATION = 33
    _ERROR_NOT_LOCKED = 158
    # Offset 2**62 keeps mandatory Windows locks completely clear of lockfile contents (e.g. PID/stamps).
    _LOCK_OFFSET_LOW = 0
    _LOCK_OFFSET_HIGH = 0x40000000

    class _OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_void_p),
            ("InternalHigh", ctypes.c_void_p),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.LockFileEx.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_OVERLAPPED),
    ]
    _kernel32.LockFileEx.restype = wintypes.BOOL
    _kernel32.UnlockFileEx.argtypes = [
        wintypes.HANDLE, wintypes.DWORD,
        wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_OVERLAPPED),
    ]
    _kernel32.UnlockFileEx.restype = wintypes.BOOL

    def _overlapped() -> _OVERLAPPED:
        return _OVERLAPPED(Offset=_LOCK_OFFSET_LOW, OffsetHigh=_LOCK_OFFSET_HIGH)

    # flock keeps what a descriptor holds: taking the same lock again does nothing, and a change of mode removes
    # the lock and makes the new one. LockFileEx cannot say which handle holds a byte, so each handle also locks
    # a byte of its own, one per mode and named by the process and the handle: a lock the kernel drops when the
    # handle closes, and one no other process or handle can hold. That byte is the record of what this handle
    # holds, so a waiter is never let in between a release and a lock the holder never meant to give up (#519).
    def _own_byte(handle: int, exclusive: bool) -> _OVERLAPPED:
        position = (1 << 62) + 2 + (os.getpid() << 33) + ((handle & 0xFFFFFFFF) << 1) + (1 if exclusive else 0)
        return _OVERLAPPED(Offset=position & 0xFFFFFFFF, OffsetHigh=position >> 32)

    def _take_own_byte(handle: int, exclusive: bool) -> bool:
        """True when this handle did not hold the mode and now does; False when it already did."""
        if _kernel32.LockFileEx(handle, _LOCKFILE_EXCLUSIVE_LOCK | _LOCKFILE_FAIL_IMMEDIATELY, 0, 1, 0,
                                ctypes.byref(_own_byte(handle, exclusive))):
            return True
        error = ctypes.get_last_error()
        if error != _ERROR_LOCK_VIOLATION:
            raise ctypes.WinError(error)
        return False

    def _drop(handle: int, overlapped: _OVERLAPPED) -> None:
        if not _kernel32.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(overlapped)):
            error = ctypes.get_last_error()
            if error not in (0, _ERROR_NOT_LOCKED):
                raise ctypes.WinError(error)

    def _win_lock(handle: int, *, exclusive: bool, blocking: bool) -> None:
        if not _take_own_byte(handle, exclusive):
            return  # this handle already holds this lock
        try:
            if _take_own_byte(handle, not exclusive):
                _drop(handle, _own_byte(handle, not exclusive))  # it did not hold the other mode
            else:  # a change of mode: the old lock goes first, as flock does it
                _drop(handle, _overlapped())
                _drop(handle, _own_byte(handle, not exclusive))
            flags = (_LOCKFILE_EXCLUSIVE_LOCK if exclusive else 0) | (0 if blocking else _LOCKFILE_FAIL_IMMEDIATELY)
            if not _kernel32.LockFileEx(handle, flags, 0, 1, 0, ctypes.byref(_overlapped())):
                error = ctypes.get_last_error()
                if error == _ERROR_LOCK_VIOLATION:
                    raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")
                raise ctypes.WinError(error)
        except BaseException:
            _drop(handle, _own_byte(handle, exclusive))
            raise

    def _lock_exclusive_fd(fd: int, *, blocking: bool) -> None:
        _win_lock(msvcrt.get_osfhandle(fd), exclusive=True, blocking=blocking)

    def _lock_shared_fd(fd: int, *, blocking: bool) -> None:
        _win_lock(msvcrt.get_osfhandle(fd), exclusive=False, blocking=blocking)

    def _unlock_fd(fd: int) -> None:
        handle = msvcrt.get_osfhandle(fd)
        for overlapped in (_overlapped(), _own_byte(handle, True), _own_byte(handle, False)):
            _drop(handle, overlapped)

    def _probe_exclusive_lock_fd(fd: int) -> bool:
        handle = msvcrt.get_osfhandle(fd)
        overlapped = _overlapped()
        if _kernel32.LockFileEx(handle, _LOCKFILE_FAIL_IMMEDIATELY, 0, 1, 0, ctypes.byref(overlapped)):
            with suppress(OSError):
                _drop(handle, overlapped)
            return False
        error = ctypes.get_last_error()
        if error == _ERROR_LOCK_VIOLATION:
            return True
        raise ctypes.WinError(error)


def _fileno(file_or_fd: int | _HasFileno) -> int:
    return file_or_fd if isinstance(file_or_fd, int) else file_or_fd.fileno()


def lock_exclusive(file_or_fd: int | _HasFileno, *, blocking: bool = True) -> None:
    """Acquire an exclusive lock on an open file object or file descriptor.

    Raises BlockingIOError when blocking=False and the lock is already held.
    """
    _lock_exclusive_fd(_fileno(file_or_fd), blocking=blocking)


def lock_shared(file_or_fd: int | _HasFileno, *, blocking: bool = True) -> None:
    """Acquire a shared lock on an open file object or file descriptor.

    Raises BlockingIOError when blocking=False and an exclusive lock is held.
    """
    _lock_shared_fd(_fileno(file_or_fd), blocking=blocking)


def unlock(file_or_fd: int | _HasFileno) -> None:
    """Release an exclusive or shared lock on an open file object or file descriptor."""
    _unlock_fd(_fileno(file_or_fd))


def is_exclusively_locked(path: Path | str) -> bool:
    """Return True when an existing file currently has an exclusive lock held on it.

    Read-only probe: never creates or modifies ``path`` and refuses to follow symlinks on POSIX.
    Returns False if ``path`` does not exist.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(os.fspath(path), flags)
    except FileNotFoundError:
        return False
    try:
        return _probe_exclusive_lock_fd(fd)
    finally:
        os.close(fd)


def open_lock_file(path: Path | str) -> IO[str]:
    """Open a lock file in append mode without following symlinks and with owner-only permissions."""
    return open(
        path,
        "a",
        encoding="utf-8",
        opener=lambda target, flags: open_no_follow(target, flags, 0o600),
    )


@contextmanager
def locked_path(path: Path | str, *, blocking: bool = True) -> Iterator[IO[str]]:
    """Open path in append mode (non-inheritable) and hold an exclusive lock for the context."""
    with open_lock_file(path) as handle:
        os.set_inheritable(handle.fileno(), False)
        lock_exclusive(handle, blocking=blocking)
        try:
            yield handle
        finally:
            with suppress(OSError):
                unlock(handle)
