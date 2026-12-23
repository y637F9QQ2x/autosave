"""Writing, listing and pruning backup copies of a database file.

A backup is written to a temporary file inside the backup folder, flushed to disk,
optionally verified, and only then renamed to its final name with ``os.replace``,
so a backup either exists completely or not at all.

On Windows, SQLite databases (every ``.bndb``) are copied with SQLite's online
backup API (see :mod:`.sqlite_backup`), which gives a transactionally consistent
snapshot even while Binary Ninja has the database open, in any journal mode.
Other files, and databases SQLite cannot read, are copied byte by byte: if the
source changes while it is copied (its size or modification time differ before
and after), the copy is discarded and repeated, and the copy is read back and
compared with the source by SHA-256.  A database with an unfinished rollback
journal or a non-empty write-ahead log is never copied that way, since such a
copy could miss data.

Where file locks belong to the whole process (Linux, macOS: see
:mod:`.live_file`), the live database is never opened with Python's sqlite3,
whose locks would not keep Binary Ninja out and whose unlock and close calls
would release Binary Ninja's own locks.  It is copied byte by byte through a
:class:`~.live_file.LiveFiles` descriptor instead, together with its
write-ahead log if it has one, and the copy is kept only when no transaction was
in progress and neither file (sizes, times, SQLite headers) changed while it was
copied; SQLite then folds the copied log into the private copy.

Every file this module deletes goes through :func:`~.deletion.delete_own_file`:
only its own temporary copies and backups of the database concerned, directly
inside their folder, are ever deleted.

Backup names are made with a :class:`NamingTemplate`; a new backup is always named
later than every existing backup of the same database, even when the wall clock
went backwards (by up to :data:`~.retention.CLOCK_SKEW_TOLERANCE`), so names stay
unique and in order.  A backup named further ahead than that (made while the clock
was wrong) does not pin the names of later backups.
"""

from __future__ import annotations

import hashlib
import io
import math
import os
import shutil
import stat
import tempfile
import time
from dataclasses import dataclass
from typing import Callable, Iterable

from ..core.errors import BackupCancelled, InsufficientSpace, RotationError, VerificationError
from ..core.naming import (
    DEFAULT_NAMING,
    TEMP_PREFIX,
    TEMP_SUFFIX,
    NamingTemplate,
    match_affixes,
    split_name,
)
from ..core.retention import CLOCK_SKEW_TOLERANCE, BackupInfo, RetentionPolicy
from ..core.timestamps import MAX_MILLIS, to_millis
from . import sqlite_backup
from .deletion import TEMP_SIDE_SUFFIXES, DeletionRefused, delete_own_file, is_temporary_name
from .live_file import FileReader, LiveFiles, read_prefix

__all__ = [
    "COPY_CHUNK_SIZE",
    "TEMP_SIDE_SUFFIXES",
    "Progress",
    "Verifier",
    "MAX_COPY_ATTEMPTS",
    "MAX_NAME_ATTEMPTS",
    "MAX_SCAN_ENTRIES",
    "PruneResult",
    "database_footprint",
    "discard_backup",
    "list_backups",
    "prune_backups",
    "remove_stale_temp_files",
    "restore_copy",
    "rotate_backup",
]

COPY_CHUNK_SIZE = 1 << 20
_MIB = 1 << 20
MAX_COPY_ATTEMPTS = 3
MAX_NAME_ATTEMPTS = 1000
MAX_SCAN_ENTRIES = 100_000
"""Directory entries examined per listing.  A folder with more entries is not used
at all (its backups are neither listed nor pruned), so the result never depends on
the order in which the file system returns them."""
DATABASE_HEADER_BYTES = 100
WAL_HEADER_BYTES = 32

Progress = Callable[[int, int], bool]
"""``progress(bytes or pages done, total) -> keep going``; False cancels the copy."""
Verifier = Callable[[str], "str | None"]
"""``verify(temporary copy) -> problem``; a problem discards the copy."""


@dataclass(frozen=True)
class PruneResult:
    deleted: tuple[str, ...]
    """Deleted backup paths, oldest first."""
    failed: tuple[tuple[str, str], ...]
    """``(path, reason)`` for backups that should have been deleted but were not."""
    kept: tuple[BackupInfo, ...]
    """Remaining backups, newest first."""
    dropped_by_size: int = 0
    """Backups the retention tiers wanted that were deleted to stay within the
    size limit (see :attr:`~..core.retention.RetentionPlan.dropped_by_size`).
    Only backups that are actually gone count, not ones whose deletion failed."""


def _template(naming: str | NamingTemplate) -> NamingTemplate:
    if isinstance(naming, NamingTemplate):
        return naming
    return NamingTemplate(naming)


def _check_path(path: object, what: str) -> str:
    if not isinstance(path, str):
        raise TypeError(f"{what} must be a str")
    if not path or "\x00" in path:
        raise RotationError(f"{what} is empty or contains a NUL character")
    return path


def _finite(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a number")
    try:
        result = float(value)
    except OverflowError:
        raise ValueError(f"{name} must be finite") from None
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite")
    return result


def _reason(exc: BaseException) -> str:
    if isinstance(exc, OSError) and exc.strerror:
        return exc.strerror
    return str(exc) or type(exc).__name__


def _silent_remove(path: str | None) -> None:
    """Delete the temporary copy at ``path`` that the calling function created, and
    the files SQLite may have written next to it; problems are ignored."""
    if path is None:
        return
    folder = os.path.dirname(os.path.abspath(path))
    for name in (path,) + tuple(path + suffix for suffix in TEMP_SIDE_SUFFIXES):
        try:
            delete_own_file(name, folder, is_temporary_name)
        except (OSError, RotationError):
            pass


def _backup_names(src_name: str, naming: str | NamingTemplate) -> tuple[str, str]:
    """``(prefix, suffix)``: the text around the timestamp in the backup names of ``src_name``."""
    stem, ext = split_name(_check_path(src_name, "src_name"))
    return _template(naming).affixes(stem, ext)


def _signature(path: str) -> tuple[int, int, int, int]:
    info = os.stat(path)
    if not stat.S_ISREG(info.st_mode):
        raise RotationError(f"{path} is not a regular file")
    return (info.st_size, info.st_mtime_ns, info.st_ino, info.st_dev)


def _write_ahead_log(path: str) -> tuple[int, float] | None:
    """Size and modification time of ``<path>-wal``, ``None`` when there is none."""
    try:
        info = os.stat(path + "-wal")
    except (FileNotFoundError, NotADirectoryError):
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return info.st_size, info.st_mtime


def database_footprint(path: str) -> tuple[int, float]:
    """``(bytes, last change)`` of the database at ``path`` with its write-ahead log.

    The size is the database's plus that of ``<path>-wal`` (a backup copies the log
    too, or the pages it holds), the time the later of their modification times (a
    save in WAL mode may only touch the log).  A missing log counts as nothing;
    problems with the database itself raise ``OSError``.
    """
    info = os.stat(path)
    size, changed = info.st_size, info.st_mtime
    log = _write_ahead_log(path)
    if log is not None:
        size += log[0]
        changed = max(changed, log[1])
    return size, changed


def list_backups(
    backup_dir: str, src_name: str, naming: str | NamingTemplate = DEFAULT_NAMING
) -> list[BackupInfo]:
    """Backups of ``src_name`` in ``backup_dir``, oldest first.

    Only regular files whose names the template produces for this source count;
    symbolic links, folders, temporary files and unrelated files are ignored.  A
    missing folder has no backups.  Entries that vanish while the folder is read
    are skipped.  A folder with more than :data:`MAX_SCAN_ENTRIES` entries raises
    :class:`RotationError` (its backups are neither listed nor pruned).
    """
    template = _template(naming)
    _check_path(backup_dir, "backup_dir")
    prefix, suffix = _backup_names(src_name, template)
    found: list[BackupInfo] = []
    try:
        with os.scandir(backup_dir) as entries:
            for index, entry in enumerate(entries):
                if index >= MAX_SCAN_ENTRIES:
                    # Which entries come first depends on the file system: listing
                    # only some of them would make the result depend on it too.
                    raise RotationError(
                        f"{backup_dir} has more than {MAX_SCAN_ENTRIES} entries; its backups are not listed or pruned"
                    )
                millis = match_affixes(entry.name, prefix, suffix)
                if millis is None:
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    size = entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
                found.append(BackupInfo(entry.path, size, millis / 1000))
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError as exc:
        raise RotationError(f"cannot list {backup_dir}: {_reason(exc)}") from exc
    found.sort(key=lambda backup: (backup.timestamp, backup.path))
    return found


def _new_temp(backup_dir: str) -> tuple[int, str]:
    return tempfile.mkstemp(prefix=TEMP_PREFIX, suffix=TEMP_SUFFIX, dir=backup_dir)


def _sha256_of(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(COPY_CHUNK_SIZE)
            if not chunk:
                return digest.hexdigest()
            digest.update(chunk)


def _keep_going(progress: Progress | None, done: int, total: int) -> None:
    if progress is not None and not progress(done, total):
        raise BackupCancelled("the backup was cancelled")


def _stream(
    reader: FileReader,
    out: "io.BufferedWriter",
    max_bytes: int | None,
    progress: Progress | None,
    done: int,
    total: int,
) -> tuple[int, str]:
    """Copy everything ``reader`` reads into ``out``; ``(bytes copied, SHA-256)``.

    ``done`` bytes of ``total`` were copied before (for ``progress`` and ``max_bytes``)."""
    copied = 0
    digest = hashlib.sha256()
    while True:
        _keep_going(progress, done + copied, total)
        chunk = reader.read(copied, COPY_CHUNK_SIZE)
        if not chunk:
            return copied, digest.hexdigest()
        copied += len(chunk)
        if max_bytes is not None and done + copied > max_bytes:
            raise RotationError(f"{reader.path} grew beyond {max_bytes} bytes while it was copied")
        digest.update(chunk)
        out.write(chunk)


def _open_temp(backup_dir: str) -> tuple["io.BufferedWriter", str]:
    fd, temp_path = _new_temp(backup_dir)
    try:
        return os.fdopen(fd, "wb"), temp_path
    except BaseException:
        os.close(fd)
        _silent_remove(temp_path)
        raise


def _copy_once(
    src_path: str,
    backup_dir: str,
    max_bytes: int | None,
    progress: Progress | None = None,
    live: LiveFiles | None = None,
) -> str | None:
    """Copy byte by byte into a new temporary file; ``None`` when the source changed meanwhile."""
    # Without process locks every read opens and closes its own descriptor, so this
    # LiveFiles keeps nothing open and needs no closing.
    files = LiveFiles(process_locks=False) if live is None else live
    before = _signature(src_path)
    if max_bytes is not None and before[0] > max_bytes:
        raise RotationError(f"{src_path} is larger than {max_bytes} bytes")
    out, temp_path = _open_temp(backup_dir)
    try:
        with out, files.reader(src_path) as source:
            copied, digest = _stream(source, out, max_bytes, progress, 0, before[0])
            out.flush()
            os.fsync(out.fileno())
        after = _signature(src_path)
        if before == after and copied == before[0] and _sha256_of(temp_path) != digest:
            raise RotationError(f"the copy of {src_path} could not be read back unchanged")
    except BaseException:
        _silent_remove(temp_path)
        raise
    if before != after or copied != before[0]:
        _silent_remove(temp_path)
        return None
    return temp_path


def _side_state(path: str, live: LiveFiles) -> tuple[tuple[int, int, int, int], bytes] | None:
    """Signature and header of a write-ahead log, ``None`` when there is none."""
    try:
        signature = _signature(path)
    except FileNotFoundError:
        return None
    head = read_prefix(path, WAL_HEADER_BYTES, live) if signature[0] else b""
    return signature, head


def _live_state(src_path: str, live: LiveFiles) -> tuple[object, ...]:
    """What must not change while a live database is copied without SQLite's locks:
    the size, times and header of the database and of its write-ahead log."""
    return (
        _signature(src_path),
        read_prefix(src_path, DATABASE_HEADER_BYTES, live),
        _side_state(src_path + "-wal", live),
    )


def _copy_live_database_once(
    src_path: str, backup_dir: str, max_bytes: int | None, progress: Progress | None, live: LiveFiles
) -> str | None:
    """A consistent byte copy of a live database, ``None`` when it changed meanwhile.

    Used where SQLite's locks cannot keep Binary Ninja and this copy apart (see
    :mod:`.live_file`): the copy is kept only if no transaction was in progress
    before or after it and nothing about the database or its log changed.
    """
    problem = sqlite_backup.pending_journal(src_path, wal=False)
    if problem is not None:
        raise RotationError(f"{src_path} cannot be copied safely right now: {problem}")
    before = _live_state(src_path, live)
    size = before[0][0]  # type: ignore[index]
    wal = before[2]
    wal_size = 0 if wal is None else wal[0][0]  # type: ignore[index]
    if max_bytes is not None and size > max_bytes:
        raise RotationError(f"{src_path} is larger than {max_bytes} bytes")
    if wal_size and not sqlite_backup.AVAILABLE:  # nothing could fold the log into the copy
        raise RotationError(f"{src_path} cannot be copied safely right now: it has a write-ahead log")
    total = size + wal_size
    out, temp_path = _open_temp(backup_dir)
    try:
        with out, live.reader(src_path) as source:
            copied, digest = _stream(source, out, max_bytes, progress, 0, total)
            out.flush()
            os.fsync(out.fileno())
        wal_copied, wal_digest = 0, ""
        if wal_size:
            with open(temp_path + "-wal", "xb") as log, live.reader(src_path + "-wal") as source:
                wal_copied, wal_digest = _stream(source, log, None, progress, copied, total)
                log.flush()
                os.fsync(log.fileno())
        after = _live_state(src_path, live)
        unchanged = (
            before == after
            and copied == size
            and wal_copied == wal_size
            and sqlite_backup.pending_journal(src_path, wal=False) is None
        )
        if not unchanged:
            _silent_remove(temp_path)
            return None
        if _sha256_of(temp_path) != digest or (wal_size and _sha256_of(temp_path + "-wal") != wal_digest):
            raise RotationError(f"the copy of {src_path} could not be read back unchanged")
        if wal_size:
            sqlite_backup.merge_wal(temp_path)  # a standalone copy, like SQLite's own backups
            if max_bytes is not None and os.path.getsize(temp_path) > max_bytes:
                raise RotationError(f"{src_path} grew beyond {max_bytes} bytes while it was copied")
            _fsync_file(temp_path)
        _keep_going(progress, total, total)
    except BaseException:
        _silent_remove(temp_path)
        raise
    return temp_path


def _fsync_file(path: str) -> None:
    fd = os.open(path, os.O_RDWR | getattr(os, "O_BINARY", 0))  # Windows cannot flush read-only handles
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _snapshot_once(src_path: str, backup_dir: str, max_bytes: int | None, progress: Progress | None) -> str:
    """A consistent SQLite snapshot in a new temporary file (see :mod:`.sqlite_backup`)."""
    size = os.stat(src_path).st_size
    if max_bytes is not None and size > max_bytes:
        raise RotationError(f"{src_path} is larger than {max_bytes} bytes")
    fd, temp_path = _new_temp(backup_dir)
    try:
        try:
            handle = os.fdopen(fd, "wb")
        except BaseException:
            os.close(fd)
            raise
        handle.close()  # SQLite opens the file by name
        sqlite_backup.snapshot(src_path, temp_path, progress=progress)
        if max_bytes is not None and os.path.getsize(temp_path) > max_bytes:
            raise RotationError(f"{src_path} grew beyond {max_bytes} bytes while it was copied")
        _fsync_file(temp_path)
    except BaseException:
        _silent_remove(temp_path)
        raise
    return temp_path


def _check_free_space(backup_dir: str, size: int, min_free: int | None) -> None:
    """Refuse a copy that would leave less than ``min_free`` bytes on the drive."""
    if min_free is None:
        return
    try:
        free = shutil.disk_usage(backup_dir).free
    except (OSError, ValueError):
        return  # unknown: do not block backups on it
    if free - size < min_free:
        raise InsufficientSpace(
            f"the backup drive has {free / _MIB:.0f} MiB free, but the copy needs {size / _MIB:.0f} MiB "
            f"and {min_free / _MIB:.0f} MiB must stay free for Binary Ninja's own saves"
        )


def _make_copy(src_path: str, backup_dir: str, max_bytes: int | None, progress: Progress | None, live: LiveFiles) -> str:
    if sqlite_backup.has_sqlite_magic(src_path, live=live):
        if live.process_locks:
            for _ in range(MAX_COPY_ATTEMPTS):
                temp_path = _copy_live_database_once(src_path, backup_dir, max_bytes, progress, live)
                if temp_path is not None:
                    return temp_path
            raise RotationError(f"{src_path} kept changing while it was copied")
        if sqlite_backup.AVAILABLE:
            try:
                return _snapshot_once(src_path, backup_dir, max_bytes, progress)
            except sqlite_backup.SnapshotUnavailable:
                pass  # SQLite cannot read it: copy the bytes and let verification judge them
        problem = sqlite_backup.pending_journal(src_path)
        if problem is not None:
            raise RotationError(f"{src_path} cannot be copied safely right now: {problem}")
    for _ in range(MAX_COPY_ATTEMPTS):
        temp_path = _copy_once(src_path, backup_dir, max_bytes, progress, live)
        if temp_path is not None:
            return temp_path
    raise RotationError(f"{src_path} kept changing while it was copied")


def _fsync_directory(path: str) -> None:
    if os.name == "nt":  # directories cannot be opened (or fsynced) on Windows
        return
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def rotate_backup(
    src_path: str,
    backup_dir: str,
    naming: str | NamingTemplate = DEFAULT_NAMING,
    *,
    now: float | None = None,
    max_bytes: int | None = None,
    name: str | None = None,
    verify: Verifier | None = None,
    progress: Progress | None = None,
    min_free: int | None = None,
    live: LiveFiles | None = None,
) -> str:
    """Copy ``src_path`` into ``backup_dir`` under a timestamped name; return the path.

    ``now`` is the backup time in POSIX seconds (default: the current time) and
    ``max_bytes`` an optional size cap.  ``name`` is the file name the backup is
    named after (default: the name of ``src_path``).  ``verify`` checks the
    temporary copy before it gets its final name; a problem raises
    :class:`VerificationError`.  ``progress`` is told how far the copy is and can
    cancel it (:class:`BackupCancelled`).  ``min_free`` is the free space in bytes
    that must remain on the drive after the copy (:class:`InsufficientSpace`).
    ``live`` reads the source (see :mod:`.live_file`; default: a
    :class:`~.live_file.LiveFiles` for this call only, closed when it returns).
    The folder is created when needed.  Raises :class:`NamingError` for an
    unusable template and :class:`RotationError` for everything else; on failure
    no partial file is left behind.
    """
    template = _template(naming)
    _check_path(src_path, "src_path")
    if live is not None and not isinstance(live, LiveFiles):
        raise TypeError("live must be a LiveFiles or None")
    _check_path(backup_dir, "backup_dir")
    label = _check_path(src_path if name is None else name, "name")
    seconds = _finite(time.time() if now is None else now, "now")
    for value, what in ((max_bytes, "max_bytes"), (min_free, "min_free")):
        if value is not None:
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{what} must be an int or None")
            if value < 0:
                raise ValueError(f"{what} must not be negative")
    stem, ext = split_name(label)
    try:
        # A clock set before 1970 still produces a valid (1970) name.
        millis = to_millis(max(0.0, seconds))
    except ValueError as exc:
        raise RotationError(f"cannot name the backup: {exc}") from exc
    # Validate the template against this source before touching the disk.
    template.render_millis(stem, ext, millis)
    try:
        size = _signature(src_path)[0]
        log = _write_ahead_log(src_path)
    except OSError as exc:
        raise RotationError(f"cannot read {src_path}: {_reason(exc)}") from exc
    try:
        os.makedirs(backup_dir, exist_ok=True)
    except OSError as exc:
        raise RotationError(f"cannot create {backup_dir}: {_reason(exc)}") from exc
    if not os.path.isdir(backup_dir):
        raise RotationError(f"{backup_dir} is not a folder")
    # A write-ahead log is copied too (or its pages end up in the copy).
    _check_free_space(backup_dir, size + (0 if log is None else log[0]), min_free)
    try:
        existing = list_backups(backup_dir, label, template)
    except RotationError:
        existing = []
    if existing:
        newest = round(existing[-1].timestamp * 1000)
        # Named after the newest backup if the clock went back a little; a backup
        # named far ahead (made while the clock was wrong) does not pin the names.
        if millis <= newest <= millis + round(CLOCK_SKEW_TOLERANCE * 1000):
            millis = newest + 1
    temp_path: str | None = None
    files = LiveFiles() if live is None else live
    try:
        temp_path = _make_copy(src_path, backup_dir, max_bytes, progress, files)
        if verify is not None:
            problem = verify(temp_path)
            if problem is not None:
                raise VerificationError(problem)
        for _ in range(MAX_NAME_ATTEMPTS):
            if millis > MAX_MILLIS:
                break
            final_path = os.path.join(backup_dir, template.render_millis(stem, ext, millis))
            if os.path.lexists(final_path):
                millis += 1
                continue
            os.replace(temp_path, final_path)
            temp_path = None
            _fsync_directory(backup_dir)
            return final_path
        raise RotationError(f"no free backup file name in {backup_dir}")
    except OSError as exc:
        raise RotationError(f"cannot back up {src_path}: {_reason(exc)}") from exc
    finally:
        _silent_remove(temp_path)
        if live is None:
            files.close()


def restore_copy(backup_path: str, target_path: str, *, progress: Progress | None = None) -> str:
    """Copy the backup at ``backup_path`` to ``target_path`` atomically; return the target.

    The copy is written to a temporary file next to the target, flushed, read back
    and compared with the backup by SHA-256, and then renamed, so ``target_path``
    is either the complete copy or unchanged.  Raises :class:`RotationError` (and
    :class:`BackupCancelled` when ``progress`` says so).
    """
    _check_path(backup_path, "backup_path")
    _check_path(target_path, "target_path")
    temp_path: str | None = None
    try:
        if not stat.S_ISREG(os.stat(backup_path).st_mode):
            raise RotationError(f"{backup_path} is not a regular file")
        directory = os.path.dirname(os.path.abspath(target_path))
        for _ in range(MAX_COPY_ATTEMPTS):
            temp_path = _copy_once(backup_path, directory, None, progress)
            if temp_path is not None:
                break
        if temp_path is None:
            raise RotationError(f"{backup_path} kept changing while it was copied")
        os.replace(temp_path, target_path)
        temp_path = None
        _fsync_directory(directory)
    except OSError as exc:
        raise RotationError(f"cannot restore {backup_path}: {_reason(exc)}") from exc
    finally:
        _silent_remove(temp_path)
    return target_path


def prune_backups(
    backup_dir: str,
    src_name: str,
    naming: str | NamingTemplate,
    policy: RetentionPolicy,
    *,
    protect: Iterable[str] = (),
    now: float | None = None,
) -> PruneResult:
    """Delete the backups of ``src_name`` that ``policy`` does not keep.

    ``now`` is the current time (see :meth:`RetentionPolicy.plan`).  Only regular
    files directly inside ``backup_dir`` whose names are backup names of
    ``src_name`` are ever deleted (see :func:`~.deletion.delete_own_file`);
    anything that resolves elsewhere (for example through a link) is reported as
    failed.
    """
    if not isinstance(policy, RetentionPolicy):
        raise TypeError("policy must be a RetentionPolicy")
    backups = list_backups(backup_dir, src_name, naming)
    plan = policy.plan(backups, protect, now=now)
    is_backup = _backup_name_test(src_name, naming)
    deleted: list[str] = []
    failed: list[tuple[str, str]] = []
    for backup in plan.delete:
        try:
            delete_own_file(backup.path, backup_dir, is_backup)
        except FileNotFoundError:
            pass  # already gone, which is what we wanted
        except DeletionRefused as exc:
            failed.append((backup.path, str(exc)))
            continue
        except OSError as exc:
            failed.append((backup.path, _reason(exc)))
            continue
        deleted.append(backup.path)
    dropped_by_size = sum(1 for path in deleted if path in plan.size_dropped)
    return PruneResult(deleted=tuple(deleted), failed=tuple(failed), kept=plan.keep, dropped_by_size=dropped_by_size)


def _backup_name_test(src_name: str, naming: str | NamingTemplate) -> Callable[[str], bool]:
    """``is_backup(file name)``: whether a name is a backup name of ``src_name``."""
    prefix, suffix = _backup_names(src_name, naming)

    def is_backup(name: str) -> bool:
        return match_affixes(name, prefix, suffix) is not None

    return is_backup


def discard_backup(path: str, backup_dir: str, src_name: str, naming: str | NamingTemplate = DEFAULT_NAMING) -> None:
    """Delete the backup at ``path`` that the caller has just written with
    :func:`rotate_backup` and that then failed a later check.

    Only a file directly inside ``backup_dir`` with a backup name of ``src_name``
    is deleted (see :func:`~.deletion.delete_own_file`); problems are ignored.
    """
    _check_path(path, "path")
    _check_path(backup_dir, "backup_dir")
    try:
        delete_own_file(path, backup_dir, _backup_name_test(src_name, naming))
    except (OSError, RotationError):
        pass


def remove_stale_temp_files(backup_dir: str, now: float, max_age: float = 3600.0) -> list[str]:
    """Delete temporary backup files older than ``max_age`` seconds; return their paths.

    Such files (and the journal files SQLite writes next to them) are left behind
    only when Binary Ninja exits in the middle of a copy.  Errors are ignored:
    this is housekeeping.  Nothing is deleted in a folder with more than
    :data:`MAX_SCAN_ENTRIES` entries (as :func:`list_backups` does not use it).
    """
    _check_path(backup_dir, "backup_dir")
    now = _finite(now, "now")
    max_age = _finite(max_age, "max_age")
    stale: list[str] = []
    try:
        with os.scandir(backup_dir) as entries:
            for index, entry in enumerate(entries):
                if index >= MAX_SCAN_ENTRIES:
                    return []
                if not is_temporary_name(entry.name):
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    if now - entry.stat(follow_symlinks=False).st_mtime < max_age:
                        continue
                except OSError:
                    continue
                stale.append(entry.path)
    except OSError:
        return []
    removed: list[str] = []
    for path in sorted(stale):
        try:
            delete_own_file(path, backup_dir, is_temporary_name)
        except (OSError, RotationError):
            continue
        removed.append(path)
    return removed
