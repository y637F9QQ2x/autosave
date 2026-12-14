"""Consistent snapshots and integrity checks of SQLite databases.

Binary Ninja keeps its database (an SQLite file) open while Autosave backs it up.
A byte-by-byte copy of the main file can miss committed pages that still sit in
the write-ahead log (``<db>-wal``), or catch the file in the middle of a rollback
transaction (``<db>-journal``), and the copy then looks fine but lacks data.  The
SQLite online backup API, used here through the standard library's
:mod:`sqlite3`, reads the database through SQLite's own locking and writes a
transactionally consistent snapshot in every journal mode.

That holds only where SQLite's file locks keep two connections in one process
apart, which is not the case on Linux and macOS (see :mod:`.live_file`): there
the live database is copied byte by byte instead, and :func:`merge_wal` turns
the private copy (with its copied write-ahead log) into a standalone database.

A backup never waits forever for Binary Ninja: SQLite's backup loop retries a
locked source without end, so :func:`snapshot` gives up (:class:`SnapshotLocked`)
once the source has stayed locked for :data:`LOCK_TIMEOUT` seconds, or after it
had to restart :data:`MAX_RESTARTS` times because the source kept changing.

Safety rules for this module: the source database is only ever opened read-only
(and never where file locks belong to the process), only Autosave's own private
copies are opened for writing, extensions are never loaded, and no SQL other than the fixed statements below is
executed.  Copies are checked with ``PRAGMA quick_check`` (or the slower, more
thorough ``PRAGMA integrity_check``) before they are kept.
"""

from __future__ import annotations

import io
import math
import os
import time
from types import MappingProxyType
from typing import Callable

from ..core.errors import BackupCancelled, RotationError
from .live_file import LiveFiles, read_prefix
from ..core.sqlite_header import MAGIC
from .header_check import verify_copy

try:
    import sqlite3
except ImportError:  # pragma: no cover - a Python built without SQLite
    sqlite3 = None  # type: ignore[assignment]

__all__ = [
    "AVAILABLE",
    "BUSY_TIMEOUT",
    "CANCEL_POLL_STEPS",
    "LOCK_TIMEOUT",
    "MAX_RESTARTS",
    "STEP_PAGES",
    "SnapshotLocked",
    "SnapshotUnavailable",
    "check_database",
    "has_sqlite_magic",
    "merge_wal",
    "pending_journal",
    "snapshot",
    "sqlite_uri",
    "verify_backup",
]

AVAILABLE = sqlite3 is not None
"""Whether Python's sqlite3 module can be used (Binary Ninja's Python has it)."""
STEP_PAGES = 256
"""Pages copied per backup step; SQLite's read lock is released between steps,
so Binary Ninja can write to its database while a large copy runs."""
BUSY_TIMEOUT = 10.0
"""Seconds SQLite's busy handler waits for a lock at a single step (opening the
source, the first copy step); it does not bound the copy as a whole."""
LOCK_TIMEOUT = 30.0
"""Seconds a copy keeps retrying while another connection (Binary Ninja saving, or
another program) holds a lock that blocks it, before it fails with
:class:`SnapshotLocked`.  Every step that copies pages starts the wait anew."""
MAX_RESTARTS = 20
"""Times a copy may start over because the source changed before it gives up."""
CANCEL_POLL_STEPS = 100_000
"""SQLite virtual-machine instructions between two looks at the Cancel button while
a copy is checked (a check of a large database can take minutes)."""
_BLOCKED = (5, 6)
"""SQLITE_BUSY and SQLITE_LOCKED: a step that could not read the source."""
_monotonic = time.monotonic
MAX_REPORTED_PROBLEMS = 3
_URI_ESCAPES = MappingProxyType({"%": "%25", "?": "%3F", "#": "%23", " ": "%20"})
_UNVERIFIABLE = ("no such collation sequence", "no such module", "no such function")
"""Errors that mean this SQLite cannot judge the schema, not that the file is damaged."""

Progress = Callable[[int, int], bool]
"""``progress(done, total) -> keep going``; returning False cancels the copy."""


class SnapshotUnavailable(RotationError):
    """SQLite could not read the source; the caller may fall back to a raw copy."""


class SnapshotLocked(RotationError):
    """The source stayed locked, or kept changing, for too long.

    No other copy is attempted: while a lock is held the file may be in the middle
    of a write, so the backup fails and the next one tries again."""


def _describe(exc: BaseException) -> str:
    return " ".join((str(exc) or type(exc).__name__).split())


def sqlite_uri(path: str, *, immutable: bool = False) -> str:
    """A read-only SQLite ``file:`` URI for ``path`` (``immutable`` skips locking)."""
    if not isinstance(path, str) or not path or "\x00" in path:
        raise ValueError("path must be a non-empty string without NUL characters")
    text = os.path.abspath(path)
    if os.sep == "\\":
        text = text.replace("\\", "/")
    if not text.startswith("/"):
        text = "/" + text  # a drive letter: file:///C:/...
    # A UNC path (//server/share) gives file:////server/share: an empty authority
    # followed by the path, as SQLite expects.
    encoded = "".join(_URI_ESCAPES.get(char, char) for char in text)
    query = "mode=ro&immutable=1" if immutable else "mode=ro"
    return f"file://{encoded}?{query}"


def has_sqlite_magic(path: str, *, live: LiveFiles | None = None) -> bool:
    """Whether the file at ``path`` starts with the SQLite magic string.

    ``live`` reads a database Binary Ninja has open (see :mod:`.live_file`)."""
    try:
        return read_prefix(path, len(MAGIC), live) == MAGIC
    except (OSError, ValueError, TypeError, RotationError):
        return False


JOURNAL_HEADER_BYTES = 8
"""SQLite writes the magic number at the start of a rollback journal just before it
changes the database file, and zeroes it again when a kept journal is finished
(``journal_mode=PERSIST``); a journal that starts with zeros is not in use, which
is also SQLite's own test for a "hot" journal."""


def _live_journal(path: str) -> bool:
    """Whether the rollback journal at ``path`` may belong to a transaction."""
    try:
        with io.FileIO(path, "rb") as handle:  # SQLite never locks journal files
            head = handle.read(JOURNAL_HEADER_BYTES)
    except FileNotFoundError:
        return False  # it was deleted meanwhile: the transaction finished
    except (OSError, ValueError):
        return True
    return any(head)


def pending_journal(path: str, *, wal: bool = True) -> str | None:
    """Why a byte-by-byte copy of ``path`` would not be consistent right now.

    A rollback journal that starts with its magic number means a transaction is
    changing the database file (or was interrupted doing so); see
    :data:`JOURNAL_HEADER_BYTES`.  A non-empty
    write-ahead log holds committed changes that are not in the main file yet;
    ``wal=False`` leaves it out for callers that copy the log too.  ``None``
    means there is neither.
    """
    checks = [("-journal", "an unfinished transaction (a rollback journal)")]
    if wal:
        checks.append(("-wal", "committed changes that are not in the database file yet (a write-ahead log)"))
    for suffix, what in checks:
        try:
            size = os.path.getsize(path + suffix)
        except (OSError, ValueError):
            continue
        if size > 0 and (suffix != "-journal" or _live_journal(path + suffix)):
            return f"{os.path.basename(path)}{suffix} holds {what}"
    return None


def _timeout(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError("lock_timeout must be a number")
    value = float(value)
    if not math.isfinite(value) or value < 0:
        raise ValueError("lock_timeout must be a finite number of seconds, not negative")
    return value


def snapshot(
    source_path: str,
    target_path: str,
    *,
    progress: Progress | None = None,
    pages: int = STEP_PAGES,
    lock_timeout: float | None = None,
) -> None:
    """Write a consistent copy of the database at ``source_path`` to ``target_path``.

    ``target_path`` must be a new, empty file.  The copy uses the rollback-journal
    format whatever the source uses, so it can be opened (and checked) on its own.
    Raises :class:`SnapshotUnavailable` when SQLite cannot read the source,
    :class:`SnapshotLocked` when another connection keeps it locked for
    ``lock_timeout`` seconds (default :data:`LOCK_TIMEOUT`) without a step that
    copies pages (or it changes so
    often that the copy restarts more than :data:`MAX_RESTARTS` times),
    :class:`BackupCancelled` when ``progress`` returns False (it is also asked
    while the copy waits for a lock), and :class:`RotationError` when the copy
    cannot be written.
    """
    if sqlite3 is None:  # pragma: no cover - a Python built without SQLite
        raise SnapshotUnavailable("Python's sqlite3 module is not available")
    if isinstance(pages, bool) or not isinstance(pages, int) or pages == 0:
        raise ValueError("pages must be a non-zero int")
    limit = _timeout(LOCK_TIMEOUT if lock_timeout is None else lock_timeout)
    try:
        source = sqlite3.connect(sqlite_uri(source_path), uri=True, timeout=min(BUSY_TIMEOUT, limit))
    except (sqlite3.Error, ValueError, UnicodeError) as exc:
        raise SnapshotUnavailable(f"SQLite cannot open {source_path}: {_describe(exc)}") from exc
    try:
        try:
            target = sqlite3.connect(target_path, timeout=BUSY_TIMEOUT)
        except (sqlite3.Error, ValueError, UnicodeError) as exc:
            raise RotationError(f"cannot write {target_path}: {_describe(exc)}") from exc
        try:

            moved = [_monotonic()]  # when a step last copied pages (or the copy began)
            last_done = [0]
            restarts = [0]

            def report(status: int, remaining: int, total: int) -> None:
                now = _monotonic()
                done = max(0, total - remaining)
                if status in _BLOCKED:
                    waited = now - moved[0]
                    if waited >= limit:
                        raise SnapshotLocked(
                            f"{source_path} stayed locked by another connection for {waited:.0f} seconds "
                            "(Binary Ninja or another program may be writing it); the next backup tries again"
                        )
                else:
                    moved[0] = now
                    if done < last_done[0]:  # SQLite starts over when the source changed
                        restarts[0] += 1
                        if restarts[0] > MAX_RESTARTS:
                            raise SnapshotLocked(
                                f"{source_path} kept changing while it was copied "
                                f"(the copy started over {restarts[0]} times); the next backup tries again"
                            )
                    last_done[0] = done
                if progress is not None and not progress(done, max(0, total)):
                    raise BackupCancelled("the backup was cancelled")

            try:
                source.backup(target, pages=pages, progress=report)
            except sqlite3.Error as exc:
                raise SnapshotUnavailable(f"SQLite could not read {source_path}: {_describe(exc)}") from exc
            try:
                target.execute("PRAGMA journal_mode=DELETE").fetchall()
            except sqlite3.Error as exc:
                raise RotationError(f"cannot finish {target_path}: {_describe(exc)}") from exc
        finally:
            target.close()
    finally:
        source.close()


def merge_wal(path: str) -> None:
    """Make the private copy at ``path`` a standalone rollback-journal database.

    A copy taken byte by byte of a database in WAL mode comes with a copy of its
    write-ahead log (``<path>-wal``).  SQLite recovers the committed transactions
    in that log (stopping at the first frame that is incomplete or fails its
    checksum), writes them into the copy and deletes the log.  Only ever call this
    on a copy no one else has open: it writes to the file.  Raises
    :class:`RotationError`.
    """
    if sqlite3 is None:  # pragma: no cover - a Python built without SQLite
        raise RotationError("Python's sqlite3 module is not available to finish the copy")
    try:
        connection = sqlite3.connect(path, timeout=BUSY_TIMEOUT)
    except (sqlite3.Error, ValueError, UnicodeError) as exc:
        raise RotationError(f"cannot open the copy {path}: {_describe(exc)}") from exc
    try:
        try:
            row = connection.execute("PRAGMA journal_mode=DELETE").fetchone()
        except sqlite3.Error as exc:
            raise RotationError(f"cannot finish the copy {path}: {_describe(exc)}") from exc
    finally:
        connection.close()
    mode = str(row[0]).lower() if row else ""
    if mode != "delete":
        raise RotationError(f"cannot finish the copy {path}: SQLite kept journal mode {mode or 'unknown'}")


def check_database(
    path: str, *, thorough: bool = False, cancelled: Callable[[], bool] | None = None
) -> str | None:
    """``None`` when SQLite finds no damage in ``path``, else what it found.

    ``thorough`` runs ``PRAGMA integrity_check`` (which also compares every index
    with its table) instead of ``PRAGMA quick_check``.  The file is opened
    read-only and immutable, so checking never writes anything.  A schema this
    SQLite cannot fully interpret (unknown collations, modules or functions) is
    not reported as damage.  ``cancelled`` is asked every
    :data:`CANCEL_POLL_STEPS` SQLite instructions while the check runs; when it
    says so, the check stops with :class:`BackupCancelled`.

    ``integrity_check`` evaluates the expressions an index or a generated column
    stores in the file's own schema, so a crafted database could make every
    thorough check allocate gigabytes and run for minutes.  When the schema has
    an expression or partial index or a generated column (or cannot be
    inspected), the thorough check falls back to ``quick_check``.
    """
    if sqlite3 is None:  # pragma: no cover - a Python built without SQLite
        return None

    def stop() -> bool:
        try:
            return cancelled is not None and bool(cancelled())
        except Exception:  # a broken Cancel button must not fail the check
            return False

    try:
        connection = sqlite3.connect(sqlite_uri(path, immutable=True), uri=True)
    except (sqlite3.Error, ValueError, UnicodeError) as exc:
        return f"SQLite cannot open it: {_describe(exc)}"
    try:
        if cancelled is not None:
            connection.set_progress_handler(lambda: 1 if stop() else 0, CANCEL_POLL_STEPS)
        if thorough and _evaluates_schema(connection, stop):
            thorough = False
        statement = "PRAGMA integrity_check(3)" if thorough else "PRAGMA quick_check(3)"
        rows = connection.execute(statement).fetchall()
    except sqlite3.Error as exc:
        if stop():  # SQLite reports the interruption as an error
            raise BackupCancelled("the backup was cancelled") from exc
        text = _describe(exc)
        if any(marker in text for marker in _UNVERIFIABLE):
            return None
        return f"SQLite cannot read it: {text}"
    finally:
        connection.close()
    messages = [" ".join(str(row[0]).split()) for row in rows if row]
    if messages == ["ok"]:
        return None
    shown = "; ".join(messages[:MAX_REPORTED_PROBLEMS]) or "no result"
    return f"SQLite found damage: {shown}"


# Schema features whose expressions ``integrity_check`` evaluates row by row.
_EVALUATED_SCHEMA = (
    "SELECT 1 FROM sqlite_master AS s, pragma_index_list(s.name) AS i "
    "WHERE s.type = 'table' AND i.partial LIMIT 1",
    "SELECT 1 FROM sqlite_master AS s, pragma_index_list(s.name) AS i, pragma_index_xinfo(i.name) AS x "
    "WHERE s.type = 'table' AND x.cid = -2 LIMIT 1",
    "SELECT 1 FROM sqlite_master AS s, pragma_table_xinfo(s.name) AS c "
    "WHERE s.type = 'table' AND c.hidden IN (2, 3) LIMIT 1",
)


def _evaluates_schema(connection: sqlite3.Connection, stop: Callable[[], bool]) -> bool:
    """Whether the schema has an expression or partial index or a generated
    column, read without evaluating any of them.  A schema that cannot be
    inspected (an older SQLite, an unknown virtual table module) counts as one."""
    try:
        return any(connection.execute(query).fetchone() is not None for query in _EVALUATED_SCHEMA)
    except sqlite3.Error as exc:
        if stop():
            raise BackupCancelled("the backup was cancelled") from exc
        return True


def verify_backup(
    source_path: str,
    copy_path: str,
    *,
    thorough: bool = False,
    live: LiveFiles | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> str | None:
    """Why ``copy_path`` is not a good backup of ``source_path`` (``None``: it is).

    The header and length are checked first (cheap), then SQLite checks the
    content of copies that are SQLite databases.  Files that are not SQLite
    databases are accepted as they are.  ``live`` reads the source (see
    :mod:`.live_file`); SQLite only ever opens the copy.  ``cancelled`` can stop
    SQLite's check (:class:`BackupCancelled`, see :func:`check_database`).
    """
    problem = verify_copy(source_path, copy_path, live=live)
    if problem is not None:
        return problem
    if not has_sqlite_magic(copy_path):
        return None
    return check_database(copy_path, thorough=thorough, cancelled=cancelled)
