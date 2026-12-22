"""SQLite snapshots of locked and changing sources, reading through LiveFiles,
merging copied write-ahead logs, and journal checks."""

from __future__ import annotations

import os
import sqlite3
import time

import pytest

from autosave.storage import sqlite_backup
from autosave.core.errors import BackupCancelled, RotationError
from autosave.storage.live_file import LiveFiles
from autosave.storage.sqlite_backup import (
    SnapshotLocked,
    SnapshotUnavailable,
    check_database,
    has_sqlite_magic,
    merge_wal,
    pending_journal,
    snapshot,
    verify_backup,
)


def make_database(path, rows=("first",), *, wal=False):
    connection = sqlite3.connect(str(path))
    if wal:
        connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE t (x TEXT)")
    connection.executemany("INSERT INTO t VALUES (?)", [(row,) for row in rows])
    connection.commit()
    return connection


def rows_of(path):
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return [row[0] for row in connection.execute("SELECT x FROM t ORDER BY rowid")]
    finally:
        connection.close()


def hold_exclusive(path):
    """Another connection that keeps the database locked (as a long write would)."""
    holder = sqlite3.connect(str(path), isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    return holder


def empty_target(tmp_path):
    target = tmp_path / "copy.bndb"
    target.write_bytes(b"")
    return target


# ------------------------------------------------------------- real locks


def test_a_source_locked_for_too_long_fails_instead_of_waiting_forever(tmp_path):
    database = tmp_path / "db.bndb"
    make_database(database, rows=["x" * 3000 for _ in range(10)]).close()
    holder = hold_exclusive(database)
    seen = []
    target = empty_target(tmp_path)
    started = time.monotonic()
    try:
        with pytest.raises(SnapshotLocked, match="stayed locked by another connection") as caught:
            snapshot(
                str(database),
                str(target),
                progress=lambda done, total: seen.append((done, total)) or True,
                lock_timeout=0.5,
            )
    finally:
        holder.rollback()
        holder.close()
    if os.environ.get("AUTOSAVE_PERF"):  # clock budgets are opt-in: shared CI runners are slower
        assert time.monotonic() - started < 8  # bounded: neither the 10 s busy timeout nor forever
    assert isinstance(caught.value, RotationError) and not isinstance(caught.value, SnapshotUnavailable)
    assert "the next backup tries again" in str(caught.value)
    assert all(done == 0 for done, _ in seen)  # nothing was copied while it waited


def test_a_zero_lock_timeout_gives_up_at_the_first_blocked_step(tmp_path):
    database = tmp_path / "db.bndb"
    make_database(database).close()
    holder = hold_exclusive(database)
    try:
        with pytest.raises(SnapshotLocked):
            snapshot(str(database), str(empty_target(tmp_path)), lock_timeout=0)
    finally:
        holder.rollback()
        holder.close()


def test_a_lock_released_in_time_lets_the_copy_finish(tmp_path, monkeypatch):
    database = tmp_path / "db.bndb"
    make_database(database, rows=("kept",)).close()
    monkeypatch.setattr(sqlite_backup, "BUSY_TIMEOUT", 0.1)  # so the copy polls the lock
    holder = sqlite3.connect(str(database), isolation_level=None, check_same_thread=False)
    holder.execute("BEGIN EXCLUSIVE")
    holder.execute("INSERT INTO t VALUES ('written while locked')")
    target = empty_target(tmp_path)
    seen = []
    released = []

    def progress(done, total):
        # The lock is held until the copy has reported a blocked step, so the first
        # step always waits (no race with a timer on a loaded machine).
        seen.append(total)
        if total == 0 and not released:
            holder.execute("COMMIT")
            released.append(True)
        return True

    try:
        snapshot(str(database), str(target), progress=progress, lock_timeout=20)
    finally:
        holder.close()
    assert released
    assert rows_of(target) == ["kept", "written while locked"]
    assert seen[0] == 0 and seen[-1] > 0  # it waited (total unknown), then copied


def test_waiting_for_a_lock_can_be_cancelled(tmp_path, monkeypatch):
    database = tmp_path / "db.bndb"
    make_database(database).close()
    monkeypatch.setattr(sqlite_backup, "BUSY_TIMEOUT", 0.05)
    holder = hold_exclusive(database)
    calls = []

    def progress(done, total):
        calls.append((done, total))
        return len(calls) < 3  # the user presses Cancel while the copy waits

    try:
        with pytest.raises(BackupCancelled):
            snapshot(str(database), str(empty_target(tmp_path)), progress=progress, lock_timeout=30)
    finally:
        holder.rollback()
        holder.close()
    assert calls == [(0, 0)] * 3


# --------------------------------------------------------- scripted steps

BUSY, LOCKED, OK, DONE = 5, 6, 0, 101


class ScriptedSource:
    """A source connection whose backup reports scripted (status, remaining, total, time) steps."""

    def __init__(self, steps, clock):
        self.steps = steps
        self.clock = clock

    def backup(self, target, *, pages, progress):
        for status, remaining, total, at in self.steps:
            self.clock[0] = at
            progress(status, remaining, total)

    def close(self):
        pass


class Target:
    def execute(self, statement):
        class Rows:
            def fetchall(self):
                return [("delete",)]

        return Rows()

    def close(self):
        pass


def scripted(monkeypatch, steps):
    clock = [0.0]
    monkeypatch.setattr(sqlite_backup, "_monotonic", lambda: clock[0])
    connections = iter([ScriptedSource(steps, clock), Target()])
    monkeypatch.setattr(sqlite_backup.sqlite3, "connect", lambda *a, **k: next(connections))


def test_every_step_that_copies_pages_starts_the_wait_anew(monkeypatch):
    seen = []
    steps = [(BUSY, 0, 0, 29.0), (OK, 6, 10, 29.5), (BUSY, 6, 10, 59.0), (LOCKED, 6, 10, 59.4), (DONE, 0, 10, 60.0)]
    scripted(monkeypatch, steps)
    snapshot("source.bndb", "copy.bndb", progress=lambda done, total: seen.append((done, total)) or True)
    assert seen == [(0, 0), (4, 10), (4, 10), (4, 10), (10, 10)]


@pytest.mark.parametrize("blocked_for, fails", [(29.9, False), (30.0, True), (45.0, True)])
def test_the_wait_counts_from_the_last_step_that_copied_pages(monkeypatch, blocked_for, fails):
    scripted(monkeypatch, [(OK, 6, 10, 100.0), (BUSY, 6, 10, 100.0 + blocked_for), (DONE, 0, 10, 200.0)])
    if fails:
        with pytest.raises(SnapshotLocked, match=f"for {blocked_for:.0f} seconds"):
            snapshot("source.bndb", "copy.bndb")
    else:
        snapshot("source.bndb", "copy.bndb")


def test_the_default_lock_timeout_is_read_when_called(monkeypatch):
    monkeypatch.setattr(sqlite_backup, "LOCK_TIMEOUT", 2.0)
    scripted(monkeypatch, [(BUSY, 0, 0, 2.0)])
    with pytest.raises(SnapshotLocked):
        snapshot("source.bndb", "copy.bndb")


@pytest.mark.parametrize("extra", [0, 1])
def test_a_source_that_keeps_changing_is_given_up(monkeypatch, extra):
    restarts = sqlite_backup.MAX_RESTARTS + extra
    steps = []
    for index in range(restarts):
        steps += [(OK, 5, 10, float(index)), (OK, 10, 10, float(index))]  # half done, then started over
    steps.append((DONE, 0, 10, 100.0))
    scripted(monkeypatch, steps)
    if extra:
        with pytest.raises(SnapshotLocked, match=f"started over {restarts} times"):
            snapshot("source.bndb", "copy.bndb")
    else:
        snapshot("source.bndb", "copy.bndb")


@pytest.mark.parametrize(
    "bad, error",
    [(-1, ValueError), (float("nan"), ValueError), (float("inf"), ValueError), ("5", TypeError), (True, TypeError)],
)
def test_lock_timeout_must_be_a_sensible_number(tmp_path, bad, error):
    database = tmp_path / "db.bndb"
    make_database(database).close()
    with pytest.raises(error):
        snapshot(str(database), str(tmp_path / "copy.bndb"), lock_timeout=bad)


# ------------------------------------------------- reading through LiveFiles


def test_magic_and_verification_read_the_source_through_live_files(tmp_path):
    database = tmp_path / "db.bndb"
    make_database(database, rows=["z" * 5000]).close()
    copy = tmp_path / "copy.bndb"
    copy.write_bytes(database.read_bytes())
    with LiveFiles(process_locks=True) as live:
        assert has_sqlite_magic(str(database), live=live)
        assert verify_backup(str(database), str(copy), live=live) is None
        assert live.kept == 1  # one descriptor, kept: the copy is never read through it
    closed = LiveFiles(process_locks=True)
    closed.close()
    assert not has_sqlite_magic(str(database), live=closed)
    assert verify_backup(str(database), str(copy), live=closed) is None  # nothing to compare against


# ------------------------------------------------------------------ merge_wal


def wal_database(path, rows):
    writer = make_database(path, rows=rows[:1], wal=True)
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.executemany("INSERT INTO t VALUES (?)", [(row,) for row in rows[1:]])
    writer.commit()
    return writer


def test_merge_wal_folds_a_copied_log_into_the_copy(tmp_path):
    database = tmp_path / "db.bndb"
    writer = wal_database(database, ["one", "two", "three"])
    copy = tmp_path / "copy.bndb"
    copy.write_bytes(database.read_bytes())
    (tmp_path / "copy.bndb-wal").write_bytes((tmp_path / "db.bndb-wal").read_bytes())
    writer.close()
    merge_wal(str(copy))
    assert not os.path.exists(str(copy) + "-wal") and not os.path.exists(str(copy) + "-shm")
    assert copy.read_bytes()[18:20] == b"\x01\x01"
    assert rows_of(copy) == ["one", "two", "three"] and check_database(str(copy)) is None


def test_merge_wal_ignores_a_torn_end_of_the_log(tmp_path):
    database = tmp_path / "db.bndb"
    writer = wal_database(database, ["one", "two"])
    writer.execute("INSERT INTO t VALUES ('three')")
    writer.commit()
    log = (tmp_path / "db.bndb-wal").read_bytes()
    copy = tmp_path / "copy.bndb"
    copy.write_bytes(database.read_bytes())
    (tmp_path / "copy.bndb-wal").write_bytes(log[:-100])  # the last commit frame was cut off
    writer.close()
    merge_wal(str(copy))
    assert rows_of(copy) == ["one", "two"] and check_database(str(copy)) is None


def test_merge_wal_problems(tmp_path, monkeypatch):
    garbage = tmp_path / "garbage.bndb"
    garbage.write_bytes(b"not a database at all" * 100)
    with pytest.raises(RotationError, match="cannot finish the copy"):
        merge_wal(str(garbage))
    with pytest.raises(RotationError, match="cannot open the copy"):
        merge_wal(str(tmp_path / "no-such-folder" / "copy.bndb"))

    class Connection:
        def __init__(self, row):
            self.row = row

        def execute(self, statement):
            assert statement == "PRAGMA journal_mode=DELETE"
            row = self.row

            class Cursor:
                def fetchone(self):
                    return row

            return Cursor()

        def close(self):
            pass

    for row, shown in ((("wal",), "kept journal mode wal"), (None, "kept journal mode unknown")):
        monkeypatch.setattr(sqlite_backup.sqlite3, "connect", lambda *a, row=row, **k: Connection(row))
        with pytest.raises(RotationError, match=shown):
            merge_wal(str(tmp_path / "x.bndb"))


# ------------------------------------------------------------- journal checks


def test_finished_persistent_journals_are_not_pending(tmp_path):
    database = tmp_path / "db.bndb"
    writer = make_database(database)
    writer.execute("PRAGMA journal_mode=PERSIST")
    writer.execute("INSERT INTO t VALUES ('more')")
    writer.commit()
    journal = tmp_path / "db.bndb-journal"
    assert journal.stat().st_size > 0 and not any(journal.read_bytes()[:8])  # kept, header zeroed
    assert pending_journal(str(database)) is None
    writer.execute("INSERT INTO t VALUES ('open transaction')")
    # Not committed, but the database file is untouched until SQLite writes the
    # journal header (SQLite's own rule: a journal starting with zero is not hot).
    assert pending_journal(str(database)) is None
    writer.execute("PRAGMA cache_size=2")
    writer.executemany("INSERT INTO t VALUES (?)", [("y" * 2000,) for _ in range(50)])  # spills to the file
    assert "unfinished transaction" in pending_journal(str(database))
    writer.rollback()
    writer.close()
    assert pending_journal(str(database)) is None


def test_journals_that_cannot_be_read_count_as_pending(tmp_path, monkeypatch):
    database = tmp_path / "db.bndb"
    make_database(database).close()
    (tmp_path / "db.bndb-journal").write_bytes(b"\x00" * 64)
    assert pending_journal(str(database)) is None

    def refuse(*args, **kwargs):
        raise PermissionError(13, "Permission denied")

    with monkeypatch.context() as patch:
        patch.setattr(sqlite_backup.io, "FileIO", refuse)
        problem = pending_journal(str(database))
    assert "unfinished transaction" in problem

    def vanished(*args, **kwargs):
        raise FileNotFoundError(2, "No such file")

    with monkeypatch.context() as patch:
        patch.setattr(sqlite_backup.io, "FileIO", vanished)
        problem = pending_journal(str(database))
    assert problem is None  # deleted meanwhile: the transaction is over


def test_pending_journal_can_leave_out_the_log(tmp_path):
    database = tmp_path / "db.bndb"
    make_database(database).close()
    (tmp_path / "db.bndb-wal").write_bytes(b"x" * 32)
    assert "write-ahead log" in pending_journal(str(database))
    assert pending_journal(str(database), wal=False) is None
