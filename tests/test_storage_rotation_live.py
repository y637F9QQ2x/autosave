"""Backups of a live database: a source another connection keeps locked, and the
lock-free byte copy used where file locks belong to the process (Linux, macOS)."""

from __future__ import annotations

import os
import sqlite3
import time
import urllib.parse

import pytest

from autosave.storage import live_file, rotation, sqlite_backup
from autosave.core.errors import RotationError
from autosave.storage.live_file import LiveFiles
from autosave.core.naming import TEMP_PREFIX
from autosave.storage.rotation import rotate_backup

T0 = 1_234_567_890.123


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


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "sample.exe.bndb"
    make_database(path, rows=["row %d" % index for index in range(200)]).close()
    return path


@pytest.fixture
def backup_dir(tmp_path):
    return tmp_path / "sample.exe.bndb.backups"


def names(folder):
    return sorted(os.listdir(folder)) if os.path.isdir(folder) else []


def no_sqlite_on(monkeypatch, path):
    """Fail if Python's sqlite3 ever opens ``path`` itself (only private copies are allowed)."""
    real_connect = sqlite_backup.sqlite3.connect
    opened = []

    live = os.path.normcase(os.path.abspath(str(path)))

    def connect(target, *args, **kwargs):
        text = str(target)
        if text.startswith("file:"):
            text = urllib.parse.unquote(text[len("file:") :].split("?")[0]).lstrip("/")
            if os.name != "nt":
                text = "/" + text
        text = os.path.normcase(os.path.abspath(text))
        opened.append(text)
        assert text != live, f"sqlite3 opened the live database: {target}"
        return real_connect(target, *args, **kwargs)

    monkeypatch.setattr(sqlite_backup.sqlite3, "connect", connect)
    return opened


# ------------------------------------------- a locked source (per-handle locks)


def test_a_locked_database_fails_the_backup_instead_of_hanging(database, backup_dir, monkeypatch):
    monkeypatch.setattr(sqlite_backup, "LOCK_TIMEOUT", 0.5)
    byte_copies = []
    monkeypatch.setattr(rotation, "_copy_once", lambda *args, **kwargs: byte_copies.append(args))
    holder = sqlite3.connect(str(database), isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    started = time.monotonic()
    try:
        with pytest.raises(RotationError, match="stayed locked by another connection"):
            rotate_backup(str(database), str(backup_dir), now=T0)
    finally:
        holder.rollback()
        holder.close()
    # A generous bound: it only catches a hang (waiting forever on the lock), not a slow runner.
    if os.environ.get("AUTOSAVE_PERF"):  # clock budgets are opt-in: shared CI runners are slower
        assert time.monotonic() - started < 30
    assert byte_copies == []  # a locked file is not copied byte by byte either
    assert names(backup_dir) == []  # no temporary file is left behind
    monkeypatch.undo()
    path = rotate_backup(str(database), str(backup_dir), now=T0)  # the next backup works
    assert rows_of(path) == rows_of(database)


# ------------------------------------------------- process-wide locks (POSIX)


def test_process_locks_copy_the_bytes_without_opening_the_database_in_sqlite(database, backup_dir, monkeypatch):
    opened = no_sqlite_on(monkeypatch, database)
    with LiveFiles(process_locks=True) as live:
        path = rotate_backup(str(database), str(backup_dir), now=T0, live=live)
        assert live.kept == 1  # read through one descriptor, which stays open for the session
        assert sqlite_backup.verify_backup(str(database), path, live=live) is None
        assert live.kept == 1
    assert live.kept == 0
    assert opened == [os.path.normcase(path)]  # SQLite only checked the finished backup
    with open(path, "rb") as copy:
        assert copy.read() == database.read_bytes()  # a byte-for-byte copy
    assert names(backup_dir) == [os.path.basename(path)]


def test_the_default_live_files_follow_the_platform_and_are_closed(database, backup_dir, monkeypatch):
    monkeypatch.setattr(live_file, "PROCESS_WIDE_LOCKS", True)
    closed = []
    real_close = LiveFiles.close
    monkeypatch.setattr(LiveFiles, "close", lambda self: closed.append(self.process_locks) or real_close(self))
    snapshots = []
    monkeypatch.setattr(rotation.sqlite_backup, "snapshot", lambda *a, **k: snapshots.append(a))
    rotate_backup(str(database), str(backup_dir), now=T0)
    assert closed == [True] and snapshots == []
    os.remove(database)  # no descriptor was left open (Windows refuses to delete open files)


def test_live_must_be_live_files(database, backup_dir):
    with pytest.raises(TypeError, match="live must be"):
        rotate_backup(str(database), str(backup_dir), now=T0, live=object())  # type: ignore[arg-type]


def test_process_locks_include_changes_that_are_only_in_the_wal(tmp_path, backup_dir, monkeypatch):
    database = tmp_path / "sample.exe.bndb"
    writer = make_database(database, rows=("one",), wal=True)
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.executemany("INSERT INTO t VALUES (?)", [("in the log %d" % index,) for index in range(50)])
    writer.commit()
    assert os.path.getsize(str(database) + "-wal") > 0
    opened = no_sqlite_on(monkeypatch, database)
    progress = []
    try:
        with LiveFiles(process_locks=True) as live:
            path = rotate_backup(
                str(database),
                str(backup_dir),
                now=T0,
                live=live,
                progress=lambda done, total: progress.append((done, total)) or True,
            )
            assert live.kept == 2  # the database and its log
    finally:
        writer.close()
    assert rows_of(path) == ["one"] + ["in the log %d" % index for index in range(50)]
    with open(path, "rb") as copy:
        assert copy.read(20)[18:20] == b"\x01\x01"  # a standalone rollback-journal database
    assert sqlite_backup.check_database(path) is None
    assert names(backup_dir) == [os.path.basename(path)]  # the log copy was folded in and removed
    assert os.path.basename(opened[0]).startswith(TEMP_PREFIX)  # SQLite first opened the private copy
    total = progress[-1][1]
    assert progress[-1] == (total, total) and total > os.path.getsize(str(database))


def test_process_locks_refuse_a_database_in_the_middle_of_a_write(database, backup_dir):
    writer = sqlite3.connect(str(database))
    writer.execute("PRAGMA cache_size=2")
    writer.executemany("INSERT INTO t VALUES (?)", [("y" * 2000,) for _ in range(50)])  # spills to the file
    try:
        with LiveFiles(process_locks=True) as live:
            with pytest.raises(RotationError, match="cannot be copied safely right now: .*unfinished transaction"):
                rotate_backup(str(database), str(backup_dir), now=T0, live=live)
    finally:
        writer.rollback()
        writer.close()
    assert names(backup_dir) == []


def test_process_locks_copy_again_when_the_database_changed_meanwhile(database, backup_dir, monkeypatch):
    real_state = rotation._live_state
    calls = []

    def state(path, live):
        calls.append(path)
        value = real_state(path, live)
        return value + (len(calls) if len(calls) <= 2 else 0,)  # the first copy sees a change

    monkeypatch.setattr(rotation, "_live_state", state)
    with LiveFiles(process_locks=True) as live:
        path = rotate_backup(str(database), str(backup_dir), now=T0, live=live)
    assert len(calls) == 4  # (before, after) twice
    assert rows_of(path) == rows_of(database)
    assert names(backup_dir) == [os.path.basename(path)]


def test_process_locks_give_up_on_a_database_that_keeps_changing(database, backup_dir, monkeypatch):
    counter = iter(range(1000))
    real_state = rotation._live_state
    monkeypatch.setattr(rotation, "_live_state", lambda path, live: real_state(path, live) + (next(counter),))
    with LiveFiles(process_locks=True) as live:
        with pytest.raises(RotationError, match="kept changing while it was copied"):
            rotate_backup(str(database), str(backup_dir), now=T0, live=live)
    assert names(backup_dir) == []


def test_process_locks_notice_a_transaction_that_started_during_the_copy(database, backup_dir, monkeypatch):
    real_pending = sqlite_backup.pending_journal
    answers = iter([None, "a journal appeared", None, None])
    monkeypatch.setattr(
        rotation.sqlite_backup, "pending_journal", lambda path, wal=True: next(answers) or real_pending(path, wal=wal)
    )
    with LiveFiles(process_locks=True) as live:
        path = rotate_backup(str(database), str(backup_dir), now=T0, live=live)
    assert rows_of(path) == rows_of(database)


def test_process_locks_size_limits(tmp_path, backup_dir):
    database = tmp_path / "sample.exe.bndb"
    writer = make_database(database, rows=("one",), wal=True)
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.executemany("INSERT INTO t VALUES (?)", [("z" * 3000,) for _ in range(20)])
    writer.commit()
    size = os.path.getsize(database)
    try:
        with LiveFiles(process_locks=True) as live:
            with pytest.raises(RotationError, match="is larger than"):
                rotate_backup(str(database), str(backup_dir), now=T0, live=live, max_bytes=size - 1)
            with pytest.raises(RotationError, match="grew beyond"):  # the log made the copy too large
                rotate_backup(str(database), str(backup_dir), now=T0, live=live, max_bytes=size)
    finally:
        writer.close()
    assert names(backup_dir) == []


def test_process_locks_need_sqlite_for_a_write_ahead_log(tmp_path, backup_dir, monkeypatch):
    database = tmp_path / "sample.exe.bndb"
    writer = make_database(database, rows=("one",), wal=True)
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute("INSERT INTO t VALUES ('two')")
    writer.commit()
    monkeypatch.setattr(sqlite_backup, "AVAILABLE", False)
    try:
        with LiveFiles(process_locks=True) as live:
            with pytest.raises(RotationError, match="it has a write-ahead log"):
                rotate_backup(str(database), str(backup_dir), now=T0, live=live)
    finally:
        writer.close()


@pytest.mark.parametrize("wal", [False, True])
def test_process_locks_read_the_copies_back(tmp_path, backup_dir, monkeypatch, wal):
    database = tmp_path / "sample.exe.bndb"
    writer = make_database(database, rows=("one",), wal=wal)
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute("INSERT INTO t VALUES ('two')")
    writer.commit()
    real_sha = rotation._sha256_of

    def misread(path):
        if wal and not str(path).endswith("-wal"):
            return real_sha(path)
        return "0" * 64  # what was written is not what was read

    monkeypatch.setattr(rotation, "_sha256_of", misread)
    try:
        with LiveFiles(process_locks=True) as live:
            with pytest.raises(RotationError, match="could not be read back unchanged"):
                rotate_backup(str(database), str(backup_dir), now=T0, live=live)
    finally:
        writer.close()
    assert names(backup_dir) == []


def test_process_locks_copy_files_that_are_not_databases(tmp_path, backup_dir):
    other = tmp_path / "notes.txt"
    other.write_bytes(b"plain text, not a database")
    with LiveFiles(process_locks=True) as live:
        path = rotate_backup(str(other), str(backup_dir), now=T0, live=live)
        assert live.kept == 1
    with open(path, "rb") as copy:
        assert copy.read() == other.read_bytes()


def test_process_locks_report_a_log_that_is_not_a_file(database, backup_dir):
    os.mkdir(str(database) + "-wal")
    with LiveFiles(process_locks=True) as live:
        with pytest.raises(RotationError, match="is not a regular file"):
            rotate_backup(str(database), str(backup_dir), now=T0, live=live)


@pytest.mark.parametrize("process_locks", [False, True])
def test_byte_copies_of_other_files_respect_the_size_limit(tmp_path, backup_dir, process_locks):
    other = tmp_path / "notes.txt"
    other.write_bytes(b"x" * 100)
    with LiveFiles(process_locks=process_locks) as live:
        with pytest.raises(RotationError, match="is larger than 99 bytes"):
            rotate_backup(str(other), str(backup_dir), now=T0, live=live, max_bytes=99)
    assert names(backup_dir) == []


@pytest.mark.parametrize("process_locks", [False, True])
def test_a_failure_to_wrap_a_byte_copy_file_closes_and_removes_it(tmp_path, backup_dir, monkeypatch, process_locks):
    other = tmp_path / "notes.txt"
    other.write_bytes(b"plain")
    created = []
    real_new_temp = rotation._new_temp

    def tracking_new_temp(folder):
        fd, path = real_new_temp(folder)
        created.append(fd)
        return fd, path

    def broken_fdopen(fd, *args, **kwargs):
        raise OSError(24, "Too many open files")

    closed = []
    real_close = os.close
    monkeypatch.setattr(rotation, "_new_temp", tracking_new_temp)
    monkeypatch.setattr(rotation.os, "fdopen", broken_fdopen)
    monkeypatch.setattr(rotation.os, "close", lambda fd: closed.append(fd) or real_close(fd))
    with LiveFiles(process_locks=process_locks) as live:
        with pytest.raises(RotationError, match="Too many open files"):
            rotate_backup(str(other), str(backup_dir), now=T0, live=live)
    monkeypatch.undo()
    assert len(created) == 1 and created[0] in closed and names(backup_dir) == []


def test_without_sqlite_a_database_with_a_pending_journal_is_not_copied(database, backup_dir, monkeypatch):
    monkeypatch.setattr(sqlite_backup, "AVAILABLE", False)
    (database.parent / (database.name + "-journal")).write_bytes(b"\xd9\xd5\x05\xf9 pending")
    with pytest.raises(RotationError, match="cannot be copied safely right now"):
        rotate_backup(str(database), str(backup_dir), now=T0)
    os.remove(str(database) + "-journal")
    path = rotate_backup(str(database), str(backup_dir), now=T0)  # byte for byte, as nothing is pending
    with open(path, "rb") as copy:
        assert copy.read() == database.read_bytes()
