"""SQLite snapshots and integrity checks on real databases written by Python's sqlite3."""

from __future__ import annotations

import os
import sqlite3

import pytest

from autosave.storage import sqlite_backup
from autosave.core.errors import BackupCancelled, RotationError
from autosave.storage.sqlite_backup import (
    SnapshotUnavailable,
    check_database,
    has_sqlite_magic,
    pending_journal,
    snapshot,
    sqlite_uri,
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


def damage(path, offset=4096, length=8):
    """Overwrite the header of page 2 (the table's root page)."""
    data = bytearray(path.read_bytes())
    data[offset : offset + length] = b"\xff" * length
    path.write_bytes(bytes(data))


# ---------------------------------------------------------------------- URIs


def test_uri_is_read_only_and_escapes_special_characters(tmp_path):
    uri = sqlite_uri(str(tmp_path / "a b#c%d?.bndb"))
    assert uri.startswith("file://") and uri.endswith("?mode=ro")
    assert "a%20b%23c%25d%3F.bndb" in uri
    assert sqlite_uri(str(tmp_path / "x.bndb"), immutable=True).endswith("?mode=ro&immutable=1")


def test_uri_shapes(monkeypatch):
    monkeypatch.setattr(sqlite_backup.os, "sep", "\\")
    monkeypatch.setattr(sqlite_backup.os.path, "abspath", lambda path: path)
    assert sqlite_uri("C:\\work\\x.bndb") == "file:///C:/work/x.bndb?mode=ro"
    assert sqlite_uri("\\\\server\\share\\x.bndb") == "file:////server/share/x.bndb?mode=ro"
    monkeypatch.setattr(sqlite_backup.os, "sep", "/")
    assert sqlite_uri("/data/work/x\\y.bndb") == "file:///data/work/x\\y.bndb?mode=ro"  # a POSIX backslash stays


@pytest.mark.parametrize("bad", ["", "a\x00b", None, 5])
def test_uri_rejects_unusable_paths(bad):
    with pytest.raises(ValueError):
        sqlite_uri(bad)  # type: ignore[arg-type]


def test_uri_opens_names_with_special_characters(tmp_path):
    path = tmp_path / "odd #1 %20 ü.bndb"
    make_database(path).close()
    connection = sqlite3.connect(sqlite_uri(str(path)), uri=True)
    try:
        assert connection.execute("SELECT count(*) FROM t").fetchone() == (1,)
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("INSERT INTO t VALUES ('no')")  # read-only
    finally:
        connection.close()


# --------------------------------------------------------- magic and journals


def test_magic_detection(tmp_path):
    database = tmp_path / "db.bndb"
    make_database(database).close()
    assert has_sqlite_magic(str(database))
    other = tmp_path / "other.bin"
    other.write_bytes(b"MZ" + bytes(100))
    assert not has_sqlite_magic(str(other))
    assert not has_sqlite_magic(str(tmp_path / "missing"))
    assert not has_sqlite_magic(str(tmp_path))  # a folder
    assert not has_sqlite_magic("a\x00b")


def test_pending_journals(tmp_path):
    database = tmp_path / "db.bndb"
    make_database(database).close()
    assert pending_journal(str(database)) is None
    (tmp_path / "db.bndb-journal").write_bytes(b"")
    (tmp_path / "db.bndb-wal").write_bytes(b"")
    assert pending_journal(str(database)) is None  # empty files hold nothing
    (tmp_path / "db.bndb-wal").write_bytes(b"x" * 32)
    assert "write-ahead log" in pending_journal(str(database))
    (tmp_path / "db.bndb-journal").write_bytes(b"x")
    assert "db.bndb-journal holds an unfinished transaction" in pending_journal(str(database))
    assert pending_journal("a\x00b") is None


# ------------------------------------------------------------------ snapshot


def test_snapshot_includes_changes_that_are_only_in_the_wal(tmp_path):
    """The case a byte copy gets wrong: committed rows that live only in <db>-wal."""
    database = tmp_path / "db.bndb"
    writer = make_database(database, rows=("one",), wal=True)
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute("INSERT INTO t VALUES ('only in the wal')")
    writer.commit()
    assert os.path.getsize(str(database) + "-wal") > 0
    raw = tmp_path / "raw.bndb"
    raw.write_bytes(database.read_bytes())
    assert check_database(str(raw)) is None  # a byte copy looks fine ...
    with pytest.raises(sqlite3.OperationalError):
        rows_of(raw)  # ... but lacks the table, which is still in the log
    target = tmp_path / "copy.bndb"
    target.write_bytes(b"")
    snapshot(str(database), str(target))
    writer.close()
    assert rows_of(target) == ["one", "only in the wal"]
    assert target.read_bytes()[18:20] == b"\x01\x01"  # the copy uses a rollback journal
    assert not os.path.exists(str(target) + "-wal")


def test_snapshot_reports_progress_and_can_be_cancelled(tmp_path):
    database = tmp_path / "db.bndb"
    make_database(database, rows=["x" * 3000 for _ in range(40)]).close()
    seen = []
    target = tmp_path / "copy.bndb"
    target.write_bytes(b"")
    snapshot(str(database), str(target), progress=lambda done, total: seen.append((done, total)) or True, pages=4)
    assert len(seen) > 2 and seen[-1][0] == seen[-1][1] > 0
    assert [done for done, _ in seen] == sorted(done for done, _ in seen)
    cancelled = tmp_path / "cancelled.bndb"
    cancelled.write_bytes(b"")
    with pytest.raises(BackupCancelled):
        snapshot(str(database), str(cancelled), progress=lambda done, total: False, pages=4)


def test_snapshot_of_files_sqlite_cannot_read(tmp_path):
    garbage = tmp_path / "garbage.bndb"
    garbage.write_bytes(b"SQLite format 3\x00" + bytes(range(256)) * 16)
    target = tmp_path / "copy.bndb"
    target.write_bytes(b"")
    with pytest.raises(SnapshotUnavailable, match="SQLite could not read"):
        snapshot(str(garbage), str(target))
    with pytest.raises(SnapshotUnavailable, match="SQLite cannot open"):
        snapshot(str(tmp_path / "missing.bndb"), str(target))
    with pytest.raises(SnapshotUnavailable):
        snapshot("a\x00b", str(target))


def test_snapshot_target_problems(tmp_path):
    database = tmp_path / "db.bndb"
    make_database(database).close()
    with pytest.raises(RotationError, match="cannot write"):
        snapshot(str(database), str(tmp_path / "no-such-folder" / "copy.bndb"))
    occupied = tmp_path / "occupied.bndb"
    occupied.write_bytes(b"this is not a database")
    with pytest.raises(SnapshotUnavailable):
        snapshot(str(database), str(occupied))  # SQLite refuses to overwrite a non-database
    with pytest.raises(ValueError):
        snapshot(str(database), str(tmp_path / "x.bndb"), pages=0)
    with pytest.raises(ValueError):
        snapshot(str(database), str(tmp_path / "x.bndb"), pages=True)


def test_snapshot_cannot_finish_the_copy(tmp_path, monkeypatch):
    database = tmp_path / "db.bndb"
    make_database(database).close()
    real_connect = sqlite3.connect

    class Failing(sqlite3.Connection):
        def execute(self, *args, **kwargs):
            raise sqlite3.OperationalError("disk I/O error")

    calls = []

    def connect(*args, **kwargs):
        calls.append(args)
        if len(calls) == 2:  # the new copy
            kwargs["factory"] = Failing
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite_backup.sqlite3, "connect", connect)
    target = tmp_path / "copy.bndb"
    target.write_bytes(b"")
    with pytest.raises(RotationError, match="cannot finish"):
        snapshot(str(database), str(target))


# --------------------------------------------------------------------- checks


def test_check_database(tmp_path):
    good = tmp_path / "good.bndb"
    make_database(good, rows=["y" * 2000 for _ in range(10)]).close()
    assert check_database(str(good)) is None
    assert check_database(str(good), thorough=True) is None
    bad = tmp_path / "bad.bndb"
    bad.write_bytes(good.read_bytes())
    damage(bad)
    problem = check_database(str(bad))
    assert problem is not None and problem.startswith("SQLite found damage: ")
    assert "\n" not in problem
    assert check_database(str(tmp_path / "missing.bndb")).startswith("SQLite cannot open it")
    not_a_database = tmp_path / "text.bndb"
    not_a_database.write_bytes(b"SQLite format 3\x00" + b"\x00" * 200)
    assert check_database(str(not_a_database)).startswith("SQLite cannot read it")
    assert check_database("a\x00b").startswith("SQLite cannot open it")


def _checks_run(monkeypatch, path, **kwargs):
    """Run a thorough check of ``path``; return the check pragmas SQLite was given."""
    real_connect = sqlite3.connect
    statements = []

    class Recording(sqlite3.Connection):
        def execute(self, sql, *args):
            statements.append(sql)
            return super().execute(sql, *args)

    def connect(*args, **kw):
        kw["factory"] = Recording
        return real_connect(*args, **kw)

    monkeypatch.setattr(sqlite_backup.sqlite3, "connect", connect)
    result = check_database(str(path), thorough=True, **kwargs)
    monkeypatch.setattr(sqlite_backup.sqlite3, "connect", real_connect)
    return result, [sql for sql in statements if sql.startswith("PRAGMA")]


@pytest.mark.parametrize("schema", [
    "CREATE TABLE extra(x); CREATE INDEX ei ON extra(length(hex(zeroblob(1000 + x))))",
    "CREATE TABLE extra(x); CREATE INDEX pi ON extra(x) WHERE length(hex(zeroblob(1000 + x))) > 0",
    "CREATE TABLE extra(x, y AS (length(hex(zeroblob(1000 + x)))))",
])
def test_a_thorough_check_never_evaluates_the_files_own_schema_expressions(tmp_path, monkeypatch, schema):
    """integrity_check evaluates index and generated-column expressions stored in
    the copy (a crafted .bndb could make each one allocate a gigabyte); such a
    schema is checked with quick_check instead."""
    crafted = tmp_path / "crafted.bndb"
    connection = make_database(crafted)
    connection.executescript(schema)
    connection.executemany("INSERT INTO extra(x) VALUES (?)", [(index,) for index in range(5)])
    connection.commit()
    connection.close()
    assert _checks_run(monkeypatch, crafted) == (None, ["PRAGMA quick_check(3)"])
    plain = tmp_path / "plain.bndb"
    connection = make_database(plain)
    connection.executescript("CREATE TABLE extra(x); CREATE INDEX ei ON extra(x)")
    connection.close()
    assert _checks_run(monkeypatch, plain) == (None, ["PRAGMA integrity_check(3)"])


def test_a_schema_that_cannot_be_inspected_gets_the_quick_check(tmp_path, monkeypatch):
    good = tmp_path / "good.bndb"
    make_database(good).close()
    monkeypatch.setattr(sqlite_backup, "_EVALUATED_SCHEMA", ("SELECT * FROM no_such_table",))
    assert _checks_run(monkeypatch, good) == (None, ["PRAGMA quick_check(3)"])
    with pytest.raises(BackupCancelled):
        _checks_run(monkeypatch, good, cancelled=lambda: True)


def test_a_long_check_can_be_cancelled(tmp_path):
    """Checking a large copy can take minutes; Cancel stops it without calling the copy damaged."""
    large = tmp_path / "large.bndb"
    make_database(large, rows=[str(index) for index in range(200_000)]).close()  # far over CANCEL_POLL_STEPS
    for thorough in (False, True):
        with pytest.raises(BackupCancelled):
            check_database(str(large), thorough=thorough, cancelled=lambda: True)
        assert check_database(str(large), thorough=thorough, cancelled=lambda: False) is None
    copy = tmp_path / "copy.bndb"
    copy.write_bytes(large.read_bytes())
    with pytest.raises(BackupCancelled):
        verify_backup(str(large), str(copy), cancelled=lambda: True)

    def broken():
        raise RuntimeError("the Cancel button is gone")

    assert check_database(str(large), cancelled=broken) is None  # a broken button does not fail the check


def test_cancel_does_not_hide_damage(tmp_path, monkeypatch):
    monkeypatch.setattr(sqlite_backup, "CANCEL_POLL_STEPS", 1)
    good = tmp_path / "good.bndb"
    make_database(good, rows=["y" * 2000 for _ in range(10)]).close()
    bad = tmp_path / "bad.bndb"
    bad.write_bytes(good.read_bytes())
    damage(bad)
    assert check_database(str(good), cancelled=lambda: False) is None
    problem = check_database(str(bad), cancelled=lambda: False)
    assert problem is not None and problem.startswith(("SQLite found damage", "SQLite cannot read it"))
    with pytest.raises(BackupCancelled):
        check_database(str(good), cancelled=lambda: True)


def test_schemas_this_sqlite_cannot_interpret_are_not_damage(tmp_path, monkeypatch):
    class Connection:
        def __init__(self, message):
            self.message = message

        def execute(self, statement):
            raise sqlite3.OperationalError(self.message)

        def close(self):
            pass

    for message, unverifiable in (("no such collation sequence: nocase2", True), ("no such module: fts9", True),
                                  ("no such function: f", True), ("database disk image is malformed", False)):
        monkeypatch.setattr(sqlite_backup.sqlite3, "connect", lambda *a, message=message, **k: Connection(message))
        result = check_database(str(tmp_path / "x.bndb"))
        assert (result is None) is unverifiable, message


def test_check_reports_at_most_a_few_problems(tmp_path, monkeypatch):
    class Cursor:
        def fetchall(self):
            return [("problem one",), ("problem\ntwo",), ("three",), ("four",)]

    class Connection:
        def execute(self, statement):
            assert statement == "PRAGMA quick_check(3)"
            return Cursor()

        def close(self):
            pass

    monkeypatch.setattr(sqlite_backup.sqlite3, "connect", lambda *a, **k: Connection())
    assert check_database(str(tmp_path / "x")) == "SQLite found damage: problem one; problem two; three"

    class Empty(Connection):
        def execute(self, statement):
            class Nothing:
                def fetchall(self):
                    return []

            return Nothing()

    monkeypatch.setattr(sqlite_backup.sqlite3, "connect", lambda *a, **k: Empty())
    assert check_database(str(tmp_path / "x")) == "SQLite found damage: no result"


def test_verify_backup(tmp_path):
    source = tmp_path / "db.bndb"
    make_database(source, rows=["z" * 5000]).close()
    copy = tmp_path / "copy.bndb"
    copy.write_bytes(source.read_bytes())
    assert verify_backup(str(source), str(copy)) is None
    copy.write_bytes(source.read_bytes()[:-4096])
    assert "header describes" in verify_backup(str(source), str(copy))  # the cheap check runs first
    copy.write_bytes(source.read_bytes())
    damage(copy)
    problem = verify_backup(str(source), str(copy), thorough=True)
    assert problem.startswith(("SQLite found damage", "SQLite cannot read it")) and "malformed" in problem
    plain = tmp_path / "plain.bin"
    plain.write_bytes(b"not sqlite")
    other = tmp_path / "plain-copy.bin"
    other.write_bytes(b"not sqlite")
    assert verify_backup(str(plain), str(other)) is None  # not a database: nothing to check
