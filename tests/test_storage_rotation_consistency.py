"""Backup rotation of real SQLite databases: consistent snapshots, verification,
progress and cancellation, free space, project naming and restoring copies."""

from __future__ import annotations

import os
import sqlite3
from collections import namedtuple

import pytest

from autosave.storage import rotation
from autosave.core.errors import BackupCancelled, InsufficientSpace, RotationError, VerificationError
from autosave.core.naming import TEMP_PREFIX
from autosave.storage.rotation import list_backups, remove_stale_temp_files, restore_copy, rotate_backup

T0 = 1_234_567_890.123
Usage = namedtuple("Usage", "total used free")


def make_database(path, rows=("first",), *, wal=False):
    connection = sqlite3.connect(str(path))
    if wal:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA wal_autocheckpoint=0")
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
    make_database(path, rows=[f"row {index}" * 50 for index in range(200)]).close()
    return path


@pytest.fixture
def backup_dir(tmp_path):
    return tmp_path / "sample.exe.bndb.backups"


def names(folder):
    return sorted(os.listdir(folder)) if os.path.isdir(folder) else []


def test_open_wal_databases_are_backed_up_completely(tmp_path, backup_dir):
    database = tmp_path / "sample.exe.bndb"
    writer = make_database(database, rows=("committed",), wal=True)
    writer.execute("INSERT INTO t VALUES ('still in the log')")
    writer.commit()  # Binary Ninja keeps its connection open like this
    path = rotate_backup(str(database), str(backup_dir), now=T0)
    writer.close()
    assert rows_of(path) == ["committed", "still in the log"]
    assert names(backup_dir) == ["sample.exe.20090213T233130.123Z.bndb"]  # no -wal, -shm or temporary files


def test_the_snapshot_path_is_used_for_databases(database, backup_dir, monkeypatch):
    used = []
    real = rotation.sqlite_backup.snapshot

    def spy(*args, **kwargs):
        used.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(rotation.sqlite_backup, "snapshot", spy)
    path = rotate_backup(str(database), str(backup_dir), now=T0)
    assert len(used) == 1 and rows_of(path) == rows_of(database)


def test_unreadable_databases_with_a_pending_journal_are_not_copied(tmp_path, backup_dir):
    garbage = tmp_path / "sample.exe.bndb"
    garbage.write_bytes(b"SQLite format 3\x00" + bytes(range(256)) * 16)
    (tmp_path / "sample.exe.bndb-journal").write_bytes(b"pending")
    with pytest.raises(RotationError, match="cannot be copied safely right now: .*unfinished transaction"):
        rotate_backup(str(garbage), str(backup_dir), now=T0)
    assert names(backup_dir) == []


def test_a_rejected_copy_never_gets_a_backup_name(database, backup_dir):
    checked = []

    def verify(path):
        checked.append(path)
        assert os.path.basename(path).startswith(TEMP_PREFIX)  # checked before the rename
        return "SQLite found damage: page 3"

    with pytest.raises(VerificationError, match="page 3"):
        rotate_backup(str(database), str(backup_dir), now=T0, verify=verify)
    assert len(checked) == 1 and names(backup_dir) == []
    path = rotate_backup(str(database), str(backup_dir), now=T0, verify=lambda path: None)
    assert names(backup_dir) == [os.path.basename(path)]


def test_progress_and_cancellation(database, backup_dir, tmp_path):
    seen = []
    rotate_backup(str(database), str(backup_dir), now=T0, progress=lambda done, total: seen.append((done, total)) or True)
    assert seen and seen[-1][0] == seen[-1][1]
    with pytest.raises(BackupCancelled):
        rotate_backup(str(database), str(backup_dir), now=T0, progress=lambda done, total: False)
    plain = tmp_path / "plain.bin"
    plain.write_bytes(b"x" * (3 * rotation.COPY_CHUNK_SIZE + 5))
    raw = []
    rotate_backup(str(plain), str(tmp_path / "plain.backups"), now=T0, progress=lambda d, t: raw.append((d, t)) or True)
    assert raw[0] == (0, plain.stat().st_size) and raw[-1] == (plain.stat().st_size, plain.stat().st_size)
    calls = iter([True, True, False])
    with pytest.raises(BackupCancelled):
        rotate_backup(str(plain), str(tmp_path / "plain.backups"), now=T0, progress=lambda d, t: next(calls))
    assert [name for name in names(tmp_path / "plain.backups") if name.startswith(TEMP_PREFIX)] == []
    assert len(names(backup_dir)) == 1


def test_free_space_is_kept_for_binary_ninja(database, backup_dir, monkeypatch):
    size = database.stat().st_size
    monkeypatch.setattr(rotation.shutil, "disk_usage", lambda path: Usage(10**12, 0, size + 999))
    with pytest.raises(InsufficientSpace, match="must stay free"):
        rotate_backup(str(database), str(backup_dir), now=T0, min_free=1000)
    assert names(backup_dir) == []
    path = rotate_backup(str(database), str(backup_dir), now=T0, min_free=999)  # exactly enough
    assert os.path.isfile(path)
    rotate_backup(str(database), str(backup_dir), now=T0 + 1)  # no reserve asked for: no check

    def unknown(path):
        raise OSError(5, "not supported")

    monkeypatch.setattr(rotation.shutil, "disk_usage", unknown)
    rotate_backup(str(database), str(backup_dir), now=T0 + 2, min_free=10**18)  # unknown space never blocks
    assert len(names(backup_dir)) == 3
    for bad in (-1, True, 1.5):
        with pytest.raises((TypeError, ValueError)):
            rotate_backup(str(database), str(backup_dir), now=T0, min_free=bad)


def test_backups_can_be_named_after_another_file(tmp_path, backup_dir):
    internal = tmp_path / "4c9a01e2b7d34f0e"
    make_database(internal).close()
    path = rotate_backup(str(internal), str(backup_dir), now=T0, name="malware.exe.bndb")
    assert os.path.basename(path) == "malware.exe.20090213T233130.123Z.bndb"
    second = rotate_backup(str(internal), str(backup_dir), now=T0, name="malware.exe.bndb")
    assert os.path.basename(second) == "malware.exe.20090213T233130.124Z.bndb"  # ordered by the given name
    assert [os.path.basename(b.path) for b in list_backups(str(backup_dir), "malware.exe.bndb")] == [
        os.path.basename(path), os.path.basename(second)]
    with pytest.raises(RotationError):
        rotate_backup(str(internal), str(backup_dir), now=T0, name="")


def test_a_copy_that_does_not_read_back_unchanged_is_discarded(tmp_path, monkeypatch):
    plain = tmp_path / "plain.bin"
    plain.write_bytes(b"payload" * 1000)
    monkeypatch.setattr(rotation, "_sha256_of", lambda path: "0" * 64)
    with pytest.raises(RotationError, match="could not be read back unchanged"):
        rotate_backup(str(plain), str(tmp_path / "out"), now=T0)
    assert names(tmp_path / "out") == []


def test_snapshot_size_cap(database, backup_dir, monkeypatch):
    size = database.stat().st_size
    with pytest.raises(RotationError, match="larger than"):
        rotate_backup(str(database), str(backup_dir), now=T0, max_bytes=size - 1)
    real = rotation.sqlite_backup.snapshot

    def growing(source, target, **kwargs):
        real(source, target, **kwargs)
        with open(target, "ab") as handle:
            handle.write(b"\x00" * 4096)

    monkeypatch.setattr(rotation.sqlite_backup, "snapshot", growing)
    with pytest.raises(RotationError, match="grew beyond"):
        rotate_backup(str(database), str(backup_dir), now=T0, max_bytes=size)
    assert names(backup_dir) == []


def test_a_failure_to_wrap_the_snapshot_file_closes_it(database, backup_dir, monkeypatch):
    closed = []
    created = []
    real_close = os.close
    real_new_temp = rotation._new_temp

    def tracking_new_temp(folder):
        fd, path = real_new_temp(folder)
        created.append(fd)
        return fd, path

    def broken_fdopen(fd, *args, **kwargs):
        raise OSError(24, "Too many open files")

    def tracking_close(fd):
        closed.append(fd)
        real_close(fd)

    monkeypatch.setattr(rotation, "_new_temp", tracking_new_temp)
    monkeypatch.setattr(rotation.os, "fdopen", broken_fdopen)
    monkeypatch.setattr(rotation.os, "close", tracking_close)
    with pytest.raises(RotationError, match="Too many open files"):
        rotate_backup(str(database), str(backup_dir), now=T0)
    monkeypatch.undo()
    assert len(created) == 1 and created[0] in closed and names(backup_dir) == []


def test_temporary_side_files_are_cleaned_up(tmp_path):
    folder = tmp_path / "backups"
    folder.mkdir()
    for name in (TEMP_PREFIX + "abc.tmp-journal", TEMP_PREFIX + "abc.tmp-wal", TEMP_PREFIX + "abc.tmp-shm",
                 TEMP_PREFIX + ".tmp-journal", TEMP_PREFIX + "abc.tmp-other", "sample.bndb-journal"):
        (folder / name).write_bytes(b"x")
    removed = remove_stale_temp_files(str(folder), now=10**10)
    assert sorted(os.path.basename(path) for path in removed) == sorted(
        [TEMP_PREFIX + "abc.tmp-journal", TEMP_PREFIX + "abc.tmp-wal", TEMP_PREFIX + "abc.tmp-shm"])
    assert sorted(os.listdir(folder)) == sorted([TEMP_PREFIX + ".tmp-journal", TEMP_PREFIX + "abc.tmp-other",
                                                 "sample.bndb-journal"])
    leftover = folder / (TEMP_PREFIX + "x.tmp")
    leftover.write_bytes(b"x")
    side = folder / (TEMP_PREFIX + "x.tmp-journal")
    side.write_bytes(b"x")
    rotation._silent_remove(str(leftover))
    assert not leftover.exists() and not side.exists()
    rotation._silent_remove(None)
    # Only names Autosave gives its temporary copies are ever deleted.
    foreign = folder / "x.tmp"
    foreign.write_bytes(b"x")
    (folder / "x.tmp-journal").write_bytes(b"x")
    rotation._silent_remove(str(foreign))
    assert foreign.exists() and (folder / "x.tmp-journal").exists()


# ----------------------------------------------------------------- restoring


def test_restore_copy(tmp_path, database, backup_dir):
    backup = rotate_backup(str(database), str(backup_dir), now=T0)
    target = tmp_path / "restored.bndb"
    assert restore_copy(backup, str(target)) == str(target)
    assert rows_of(target) == rows_of(database)
    target.write_bytes(b"old content")
    restore_copy(backup, str(target))  # the user confirmed replacing it in the save dialog
    assert rows_of(target) == rows_of(database)
    assert [name for name in os.listdir(tmp_path) if name.startswith(TEMP_PREFIX)] == []
    seen = []
    restore_copy(backup, str(target), progress=lambda done, total: seen.append(done) or True)
    assert seen[-1] == os.path.getsize(backup)


def test_restore_copy_failures(tmp_path, database, backup_dir, monkeypatch):
    backup = rotate_backup(str(database), str(backup_dir), now=T0)
    with pytest.raises(RotationError, match="cannot restore"):
        restore_copy(str(tmp_path / "missing.bndb"), str(tmp_path / "out.bndb"))
    with pytest.raises(RotationError, match="not a regular file"):
        restore_copy(str(backup_dir), str(tmp_path / "out.bndb"))
    with pytest.raises(RotationError, match="cannot restore"):
        restore_copy(backup, str(tmp_path / "no-such-folder" / "out.bndb"))
    with pytest.raises(BackupCancelled):
        restore_copy(backup, str(tmp_path / "out.bndb"), progress=lambda done, total: False)
    assert not (tmp_path / "out.bndb").exists()
    counter = iter(range(10**6))
    monkeypatch.setattr(rotation, "_signature", lambda path: (os.path.getsize(path), next(counter), 0, 0))
    with pytest.raises(RotationError, match="kept changing"):
        restore_copy(backup, str(tmp_path / "out.bndb"))
    with pytest.raises(RotationError):
        restore_copy("", str(tmp_path / "out.bndb"))
    assert [name for name in os.listdir(tmp_path) if name.startswith(TEMP_PREFIX)] == []
