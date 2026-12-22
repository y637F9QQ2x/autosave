"""Reading the database Binary Ninja has open without disturbing its file locks.

SQLite coordinates access to a database with byte-range locks.  On Windows those
locks (``LockFileEx``) belong to the file handle that took them, so Autosave's own
handles and SQLite connections cannot interfere with the locks of the SQLite
built into Binary Ninja.  The POSIX ``fcntl()`` locks used on Linux and macOS
belong to the whole *process* instead (SQLite's "How To Corrupt An SQLite
Database File", section 2.2.1):

* closing *any* descriptor of the file releases every lock the process holds on
  it, including the ones Binary Ninja's SQLite holds at that moment;
* locks taken in the same process never conflict, so a second SQLite library in
  the process (Python's :mod:`sqlite3` next to the one built into Binary Ninja)
  is not kept out while Binary Ninja writes, and its unlock calls clear Binary
  Ninja's locks.

Where locks belong to the process (:data:`PROCESS_WIDE_LOCKS`), Autosave therefore
never opens the live database with Python's :mod:`sqlite3` (see
:mod:`.rotation`), and :class:`LiveFiles` reads each live file through one
descriptor that stays open until the file's autosave session ends, so no backup
ever closes a descriptor of a database Binary Ninja may be writing.  Elsewhere a
descriptor is opened for each read and closed right after it.
"""

from __future__ import annotations

import io
import os
import threading
from contextlib import contextmanager
from typing import Iterator

from ..core.errors import RotationError

__all__ = [
    "MAX_RETIRED",
    "PROCESS_WIDE_LOCKS",
    "FileReader",
    "LiveFiles",
    "default_process_locks",
    "read_prefix",
]

MAX_RETIRED = 8
"""Descriptors of replaced files kept open per :class:`LiveFiles` (oldest closed first)."""


def default_process_locks() -> bool:
    """Whether file locks on this platform belong to the process (every POSIX system)."""
    return os.name != "nt"


PROCESS_WIDE_LOCKS = default_process_locks()
"""File locks belong to the process here, so live files are read through kept descriptors."""


def _open_descriptor(path: str) -> int:
    return os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))


_pread = getattr(os, "pread", None)
"""``os.pread`` where the platform has it (not on Windows)."""


def _read_at(fd: int, size: int, offset: int) -> bytes:
    if _pread is not None:
        return _pread(fd, size, offset)
    os.lseek(fd, offset, os.SEEK_SET)
    return os.read(fd, size)


def _identity(info: os.stat_result) -> tuple[int, int]:
    return (info.st_dev, info.st_ino)


def _check_path(path: object) -> str:
    if not isinstance(path, str) or not path or "\x00" in path:
        raise ValueError("path must be a non-empty string without NUL characters")
    return path


class FileReader:
    """Positional reads from one open file (the descriptor is not closed here)."""

    __slots__ = ("path", "_fd", "_lock")

    def __init__(self, path: str, fd: int, lock: threading.Lock) -> None:
        self.path = path
        self._fd = fd
        self._lock = lock

    def read(self, offset: int, size: int) -> bytes:
        """Up to ``size`` bytes at ``offset`` (fewer only at the end of the file)."""
        for value, what in ((offset, "offset"), (size, "size")):
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{what} must be an int")
            if value < 0:
                raise ValueError(f"{what} must not be negative")
        parts: list[bytes] = []
        wanted = size
        with self._lock:  # a shared descriptor has one file position
            while wanted > 0:
                chunk = _read_at(self._fd, wanted, offset)
                if not chunk:
                    break
                parts.append(chunk)
                offset += len(chunk)
                wanted -= len(chunk)
        return b"".join(parts)

    def stat(self) -> os.stat_result:
        """``os.fstat`` of the open file."""
        return os.fstat(self._fd)


class _Kept:
    __slots__ = ("fd", "identity", "lock")

    def __init__(self, fd: int, identity: tuple[int, int]) -> None:
        self.fd = fd
        self.identity = identity
        self.lock = threading.Lock()


class LiveFiles:
    """Read access to the files Binary Ninja has open, safe for its file locks.

    With ``process_locks`` (default: :data:`PROCESS_WIDE_LOCKS`, read when the
    object is made) each path is read through one descriptor that stays open until
    :meth:`close`; when the file at the path is replaced, a new descriptor is
    opened and the old one is kept too (up to :data:`MAX_RETIRED`), since closing
    it could release locks on a file still in use.  Without ``process_locks``
    every :meth:`reader` opens a descriptor and closes it again.  Thread-safe;
    :meth:`close` waits for readers and :meth:`hold` blocks in use to finish
    before closing anything.
    """

    def __init__(self, *, process_locks: bool | None = None, max_retired: int = MAX_RETIRED) -> None:
        if process_locks is None:
            process_locks = PROCESS_WIDE_LOCKS
        if not isinstance(process_locks, bool):
            raise TypeError("process_locks must be a bool or None")
        if isinstance(max_retired, bool) or not isinstance(max_retired, int) or max_retired < 0:
            raise ValueError("max_retired must be a non-negative int")
        self._process_locks = process_locks
        self._max_retired = max_retired
        self._lock = threading.Lock()
        self._open_lock = threading.Lock()
        self._kept: dict[str, _Kept] = {}
        self._retired: list[int] = []
        self._active = 0
        self._closed = False

    @property
    def process_locks(self) -> bool:
        """File locks belong to the process: live databases are never opened with
        Python's sqlite3 and are read through kept descriptors."""
        return self._process_locks

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def kept(self) -> int:
        """Descriptors currently kept open (including those of replaced files)."""
        with self._lock:
            return len(self._kept) + len(self._retired)

    @contextmanager
    def reader(self, path: str) -> Iterator[FileReader]:
        """A :class:`FileReader` for ``path``; raises ``OSError`` when it cannot be
        opened and :class:`RotationError` after :meth:`close` (process locks only)."""
        _check_path(path)
        if not self._process_locks:
            fd = _open_descriptor(path)
            try:
                yield FileReader(path, fd, threading.Lock())
            finally:
                os.close(fd)
            return
        kept = self._acquire(path)
        try:
            yield FileReader(path, kept.fd, kept.lock)
        finally:
            self._release()

    @contextmanager
    def hold(self) -> Iterator["LiveFiles"]:
        """Keep reading possible until the block ends, even if :meth:`close` is
        called meanwhile (a backup that is running finishes normally)."""
        with self._lock:
            self._active += 1
        try:
            yield self
        finally:
            self._release()

    def close(self) -> None:
        """Close every kept descriptor (once the readers and holds in use are done)."""
        with self._lock:
            self._closed = True
            if self._active == 0:
                self._close_all()

    def __enter__(self) -> "LiveFiles":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------- internals

    def _acquire(self, path: str) -> _Kept:
        key = os.path.normcase(os.path.abspath(path))
        with self._lock:
            if self._closed and self._active == 0:
                raise RotationError(f"{path} is no longer open for backups")
            # Counted as a reader from here on, so close() leaves the descriptors to
            # the last release instead of closing them while this one opens.
            self._active += 1
        try:
            # The file I/O (which can block on a slow share) runs outside _lock, so
            # close() on the main thread never waits for it; _open_lock keeps the
            # openers one at a time, so a file never gets two kept descriptors.
            with self._open_lock:
                current = _identity(os.stat(path))
                with self._lock:
                    kept = self._kept.get(key)
                    if kept is not None and kept.identity != current:
                        del self._kept[key]
                        self._retire(kept.fd)
                        kept = None
                if kept is None:
                    fd = _open_descriptor(path)
                    try:
                        identity = _identity(os.fstat(fd))
                    except BaseException:
                        os.close(fd)
                        raise
                    kept = _Kept(fd, identity)
                    with self._lock:
                        self._kept[key] = kept
        except BaseException:
            self._release()
            raise
        return kept

    def _release(self) -> None:
        with self._lock:
            self._active -= 1
            if self._active == 0:
                if self._closed:
                    self._close_all()
                else:
                    self._trim_retired()

    def _retire(self, fd: int) -> None:
        self._retired.append(fd)  # trimmed once no reader can still be using it

    def _trim_retired(self) -> None:
        while len(self._retired) > self._max_retired:
            _close_quietly(self._retired.pop(0))

    def _close_all(self) -> None:
        descriptors = [kept.fd for kept in self._kept.values()] + self._retired
        self._kept = {}
        self._retired = []
        for fd in descriptors:
            _close_quietly(fd)


def _close_quietly(fd: int) -> None:
    try:
        os.close(fd)
    except OSError:
        pass


def read_prefix(path: str, size: int, live: LiveFiles | None = None) -> bytes:
    """The first ``size`` bytes of ``path``, read through ``live`` when given.

    Raises ``OSError`` (and :class:`RotationError` for a closed ``live``)."""
    if live is None:
        with io.FileIO(path, "rb") as handle:
            return handle.read(size)
    with live.reader(path) as reader:
        return reader.read(0, size)
