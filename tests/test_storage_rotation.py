"""Backup rotation on a real temporary folder: atomic copies, naming, listing, pruning."""

from __future__ import annotations

import os

import pytest

from autosave.storage import live_file, rotation
from autosave.core.errors import NamingError, RotationError
from autosave.core.layout import backup_file_name
from autosave.core.naming import DEFAULT_NAMING, TEMP_PREFIX, TEMP_SUFFIX, NamingTemplate
from autosave.core.retention import BackupInfo, RetentionPolicy
from autosave.storage.rotation import list_backups, prune_backups, remove_stale_temp_files, rotate_backup

T0 = 1_234_567_890.123  # 2009-02-13T23:31:30.123Z


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "sample.exe.bndb"
    path.write_bytes(b"SQLite format 3\x00" + bytes(range(256)) * 64)
    return path


@pytest.fixture
def backup_dir(tmp_path):
    return tmp_path / "sample.exe.bndb.backups"


def leftovers(folder) -> list[str]:
    return sorted(name for name in os.listdir(folder) if name.startswith(TEMP_PREFIX))


def test_backup_is_created_with_the_timestamped_name(database, backup_dir):
    path = rotate_backup(str(database), str(backup_dir), DEFAULT_NAMING, now=T0)
    assert path == str(backup_dir / "sample.exe.20090213T233130.123Z.bndb")
    assert os.path.isfile(path)
    with open(path, "rb") as copy:
        assert copy.read() == database.read_bytes()
    assert os.listdir(backup_dir) == ["sample.exe.20090213T233130.123Z.bndb"]  # no temporary files left


def test_custom_templates_and_template_objects(database, backup_dir):
    first = rotate_backup(str(database), str(backup_dir), "{timestamp}-{stem}", now=T0)
    assert os.path.basename(first) == "20090213T233130.123Z-sample.exe"
    second = rotate_backup(str(database), str(backup_dir), NamingTemplate("{stem}~{timestamp}{ext}"), now=T0)
    assert os.path.basename(second) == "sample.exe~20090213T233130.123Z.bndb"


def test_default_time_is_now(database, backup_dir):
    path = rotate_backup(str(database), str(backup_dir))
    assert NamingTemplate(DEFAULT_NAMING).match(os.path.basename(path), "sample.exe", ".bndb") is not None


def test_same_millisecond_gets_the_next_free_name(database, backup_dir):
    first = rotate_backup(str(database), str(backup_dir), now=T0)
    second = rotate_backup(str(database), str(backup_dir), now=T0)
    assert first != second
    assert os.path.basename(second) == "sample.exe.20090213T233130.124Z.bndb"


def test_names_stay_in_order_when_the_clock_goes_back(database, backup_dir):
    rotate_backup(str(database), str(backup_dir), now=T0)
    earlier = rotate_backup(str(database), str(backup_dir), now=T0 - 3600)
    assert os.path.basename(earlier) == "sample.exe.20090213T233130.124Z.bndb"
    listed = list_backups(str(backup_dir), str(database))
    assert [b.path for b in listed][-1] == earlier


def test_clock_before_1970_names_the_epoch(database, backup_dir):
    path = rotate_backup(str(database), str(backup_dir), now=-50.0)
    assert os.path.basename(path) == "sample.exe.19700101T000000.000Z.bndb"


def test_clock_beyond_year_9999(database, backup_dir):
    with pytest.raises(RotationError, match="cannot name"):
        rotate_backup(str(database), str(backup_dir), now=1e15)
    assert not backup_dir.exists()


@pytest.mark.parametrize("now, error", [("now", TypeError), (True, TypeError), (float("nan"), ValueError),
                                         (float("inf"), ValueError), (10**400, ValueError)])
def test_bad_times(database, backup_dir, now, error):
    with pytest.raises(error):
        rotate_backup(str(database), str(backup_dir), now=now)


def test_bad_arguments(database, backup_dir):
    with pytest.raises(TypeError):
        rotate_backup(None, str(backup_dir))  # type: ignore[arg-type]
    with pytest.raises(RotationError):
        rotate_backup("", str(backup_dir))
    with pytest.raises(RotationError):
        rotate_backup(str(database), "a\x00b")
    with pytest.raises(TypeError):
        rotate_backup(str(database), str(backup_dir), max_bytes=1.5)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        rotate_backup(str(database), str(backup_dir), max_bytes=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        rotate_backup(str(database), str(backup_dir), max_bytes=-1)
    with pytest.raises(NamingError):
        rotate_backup(str(database), str(backup_dir), "{stem}")
    assert not backup_dir.exists()


def test_template_problems_are_found_before_touching_the_disk(tmp_path):
    source = tmp_path / "sample"  # "aux.<...>" is a reserved device name on Windows
    with pytest.raises(NamingError):
        rotate_backup(str(source), str(tmp_path / "out"), "aux.{stem}.{timestamp}", now=T0)
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("name, expected", [
    ("con.exe.bndb", "_con.exe.20090213T233130.123Z.bndb"),
    ("aux.bndb", "_aux.20090213T233130.123Z.bndb"),
    (backup_file_name("CON"), "_CON.20090213T233130.123Z.bndb"),  # a project file named CON
    (TEMP_PREFIX + "x.bndb", "_" + TEMP_PREFIX + "x.20090213T233130.123Z.bndb"),
])
def test_databases_named_like_devices_are_backed_up(database, backup_dir, name, expected):
    """Their backups would start with a reserved name, so the stem gets a "_" in front."""
    path = rotate_backup(str(database), str(backup_dir), now=T0, name=name)
    assert os.path.basename(path) == expected
    assert [b.path for b in list_backups(str(backup_dir), name)] == [path]
    assert prune_backups(str(backup_dir), name, DEFAULT_NAMING, RetentionPolicy(max_count=1)).kept[0].path == path


def test_missing_or_unusual_sources(tmp_path, backup_dir):
    with pytest.raises(RotationError, match="cannot read"):
        rotate_backup(str(tmp_path / "missing.bndb"), str(backup_dir), now=T0)
    folder = tmp_path / "folder.bndb"
    folder.mkdir()
    with pytest.raises(RotationError, match="not a regular file"):
        rotate_backup(str(folder), str(backup_dir), now=T0)
    assert not backup_dir.exists()


def test_backup_folder_that_is_a_file(database, tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_bytes(b"x")
    with pytest.raises(RotationError):
        rotate_backup(str(database), str(blocker), now=T0)
    with pytest.raises(RotationError, match="cannot create"):
        rotate_backup(str(database), str(blocker / "sub"), now=T0)


def test_folder_check_after_creation(database, backup_dir, monkeypatch):
    monkeypatch.setattr(rotation.os.path, "isdir", lambda path: False)
    with pytest.raises(RotationError, match="is not a folder"):
        rotate_backup(str(database), str(backup_dir), now=T0)


def test_size_cap(database, backup_dir):
    size = database.stat().st_size
    assert os.path.getsize(rotate_backup(str(database), str(backup_dir), now=T0, max_bytes=size)) == size
    with pytest.raises(RotationError, match="larger than"):
        rotate_backup(str(database), str(backup_dir), now=T0, max_bytes=size - 1)
    assert leftovers(backup_dir) == []


def test_growth_during_the_copy_is_caught(database, backup_dir, monkeypatch):
    real_open_descriptor = live_file._open_descriptor
    opened = []

    def growing_open(path):
        fd = real_open_descriptor(path)
        opened.append(path)
        if path == str(database) and len(opened) == 2:  # after the magic check: the copy itself
            with open(path, "ab") as appender:
                appender.write(b"more data")
        return fd

    size = database.stat().st_size
    monkeypatch.setattr(live_file, "_open_descriptor", growing_open)
    with pytest.raises(RotationError, match="grew beyond"):
        rotate_backup(str(database), str(backup_dir), now=T0, max_bytes=size)
    monkeypatch.undo()
    assert leftovers(backup_dir) == []


def test_a_changing_source_is_copied_again(database, backup_dir, monkeypatch):
    # Calls: the up-front check, then (before, after) for every copy attempt.  The
    # first attempt sees a change (1 -> 2) and is repeated; the second is stable.
    markers = iter([0, 1, 2, 3, 3])
    calls = []
    real = rotation._signature
    size = database.stat().st_size

    def fake_signature(path):
        real(path)
        calls.append(path)
        return (size, next(markers), 0, 0)

    monkeypatch.setattr(rotation, "_signature", fake_signature)
    path = rotate_backup(str(database), str(backup_dir), now=T0)
    assert os.path.isfile(path)
    assert len(calls) == 5
    assert leftovers(backup_dir) == []


def test_a_source_that_never_settles_fails_cleanly(database, backup_dir, monkeypatch):
    counter = iter(range(10**6))
    size = database.stat().st_size
    monkeypatch.setattr(rotation, "_signature", lambda path: (size, next(counter), 0, 0))
    with pytest.raises(RotationError, match="kept changing"):
        rotate_backup(str(database), str(backup_dir), now=T0)
    assert os.listdir(backup_dir) == []


def test_failed_rename_leaves_nothing_behind(database, backup_dir, monkeypatch):
    def refuse(source, target):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(rotation.os, "replace", refuse)
    with pytest.raises(RotationError, match="Access is denied"):
        rotate_backup(str(database), str(backup_dir), now=T0)
    monkeypatch.undo()
    assert os.listdir(backup_dir) == []


def test_failed_copy_leaves_nothing_behind(database, backup_dir, monkeypatch):
    def broken_fsync(fd):
        raise OSError(5, "I/O error")

    monkeypatch.setattr(rotation.os, "fsync", broken_fsync)
    with pytest.raises(RotationError, match="I/O error"):
        rotate_backup(str(database), str(backup_dir), now=T0)
    monkeypatch.undo()
    assert os.listdir(backup_dir) == []


def test_failure_to_wrap_the_temporary_file(database, backup_dir, monkeypatch):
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
    assert len(created) == 1 and created[0] in closed  # the descriptor was not leaked
    assert os.listdir(backup_dir) == []


def test_cleanup_problems_are_ignored(database, backup_dir, monkeypatch):
    def refuse(source, target):
        raise OSError("rename failed")  # no errno: the message is the reason

    def cannot_remove(path):
        raise PermissionError(13, "in use")

    monkeypatch.setattr(rotation.os, "replace", refuse)
    monkeypatch.setattr(rotation.os, "remove", cannot_remove)
    with pytest.raises(RotationError, match="rename failed"):
        rotate_backup(str(database), str(backup_dir), now=T0)
    monkeypatch.undo()
    for name in leftovers(backup_dir):  # the temporary file could not be removed; tidy up here
        os.remove(backup_dir / name)


def test_running_out_of_names(database, backup_dir, monkeypatch):
    monkeypatch.setattr(rotation, "MAX_NAME_ATTEMPTS", 3)
    backup_dir.mkdir()
    template = NamingTemplate(DEFAULT_NAMING)
    millis = round(T0 * 1000)
    monkeypatch.setattr(rotation, "list_backups", lambda *args, **kwargs: [])
    for offset in range(3):
        (backup_dir / template.render_millis("sample.exe", ".bndb", millis + offset)).mkdir()
    with pytest.raises(RotationError, match="no free backup file name"):
        rotate_backup(str(database), str(backup_dir), now=T0)
    assert leftovers(backup_dir) == []


def _last_possible_name(backup_dir):
    backup_dir.mkdir()
    last = NamingTemplate(DEFAULT_NAMING).render_millis("sample.exe", ".bndb", rotation.MAX_MILLIS)
    (backup_dir / last).write_bytes(b"x")


def test_a_backup_named_in_year_9999_does_not_block_later_backups(database, backup_dir):
    """A name far ahead of the clock (made while it was wrong) does not pin the next names."""
    _last_possible_name(backup_dir)
    path = rotate_backup(str(database), str(backup_dir), now=T0)
    assert os.path.basename(path) == "sample.exe.20090213T233130.123Z.bndb"
    assert leftovers(backup_dir) == []


def test_names_past_year_9999(database, backup_dir):
    _last_possible_name(backup_dir)
    with pytest.raises(RotationError, match="no free backup file name"):
        rotate_backup(str(database), str(backup_dir), now=rotation.MAX_MILLIS / 1000)
    assert leftovers(backup_dir) == []


def test_a_newest_backup_slightly_ahead_still_orders_the_names(database, backup_dir):
    """After a small step back of the clock (here 10 minutes) new names still sort last."""
    ahead = rotate_backup(str(database), str(backup_dir), now=T0 + 600)
    path = rotate_backup(str(database), str(backup_dir), now=T0)
    template = NamingTemplate(DEFAULT_NAMING)
    newest = template.match(os.path.basename(ahead), "sample.exe", ".bndb")
    assert template.match(os.path.basename(path), "sample.exe", ".bndb") == newest + 1
    assert [b.path for b in list_backups(str(backup_dir), str(database))] == [ahead, path]


def test_unlistable_backup_folder_does_not_stop_a_backup(database, backup_dir, monkeypatch):
    def broken(*args, **kwargs):
        raise RotationError("cannot list")

    monkeypatch.setattr(rotation, "list_backups", broken)
    assert os.path.isfile(rotate_backup(str(database), str(backup_dir), now=T0))


def test_directory_sync_is_best_effort(tmp_path, monkeypatch):
    monkeypatch.setattr(rotation.os, "name", "posix")
    rotation._fsync_directory(str(tmp_path))  # works or is ignored on every platform
    rotation._fsync_directory(str(tmp_path / "missing"))

    def broken(fd):
        raise OSError("unsupported")

    monkeypatch.setattr(rotation.os, "fsync", broken)
    rotation._fsync_directory(str(tmp_path))
    monkeypatch.setattr(rotation.os, "name", "nt")
    rotation._fsync_directory(str(tmp_path))


# ------------------------------------------------------------------ listing


def test_listing_round_trip(database, backup_dir):
    created = [rotate_backup(str(database), str(backup_dir), now=T0 + step * 60) for step in range(5)]
    listed = list_backups(str(backup_dir), str(database))
    assert [b.path for b in listed] == created  # oldest first
    assert all(b.size == database.stat().st_size for b in listed)
    assert [b.timestamp for b in listed] == [round(T0 + step * 60, 3) for step in range(5)]


def test_listing_ignores_everything_else(database, backup_dir):
    real = rotate_backup(str(database), str(backup_dir), now=T0)
    (backup_dir / "notes.txt").write_text("x")
    (backup_dir / "other.20090213T233130.123Z.bndb").write_bytes(b"x")  # another database
    (backup_dir / (TEMP_PREFIX + "abc" + TEMP_SUFFIX)).write_bytes(b"x")
    (backup_dir / "sample.exe.20090213T233130.999Z.bndb").mkdir()  # a folder with a backup name
    (backup_dir / "sample.exe.20230229T000000.000Z.bndb").write_bytes(b"x")  # impossible date
    try:
        os.symlink(real, str(backup_dir / "sample.exe.20090213T233131.000Z.bndb"))
    except (OSError, NotImplementedError):
        pass
    assert [b.path for b in list_backups(str(backup_dir), "sample.exe.bndb")] == [real]


def test_listing_missing_or_odd_folders(tmp_path):
    assert list_backups(str(tmp_path / "missing"), "db.bndb") == []
    blocker = tmp_path / "file"
    blocker.write_bytes(b"x")
    assert list_backups(str(blocker), "db.bndb") == []
    with pytest.raises(RotationError):
        list_backups("", "db.bndb")
    with pytest.raises(TypeError):
        list_backups(str(tmp_path), None)  # type: ignore[arg-type]


def test_listing_errors_are_reported(tmp_path, monkeypatch):
    def denied(path):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(rotation.os, "scandir", denied)
    with pytest.raises(RotationError, match="Permission denied"):
        list_backups(str(tmp_path), "db.bndb")
    assert remove_stale_temp_files(str(tmp_path), 0.0) == []


def test_listing_skips_entries_that_vanish(database, backup_dir, monkeypatch):
    rotate_backup(str(database), str(backup_dir), now=T0)
    real_scandir = os.scandir

    class Vanishing:
        def __init__(self, entry):
            self.name = entry.name
            self.path = entry.path

        def is_file(self, follow_symlinks=True):
            raise FileNotFoundError(2, "gone")

    class Wrapper:
        def __init__(self, path):
            self._iterator = real_scandir(path)

        def __enter__(self):
            return (Vanishing(entry) for entry in self._iterator)

        def __exit__(self, *exc):
            self._iterator.close()

    monkeypatch.setattr(rotation.os, "scandir", Wrapper)
    assert list_backups(str(backup_dir), str(database)) == []


def test_folders_over_the_scan_cap_are_not_used(database, backup_dir, monkeypatch):
    """Listing only part of a huge folder would depend on the file system's order."""
    created = [rotate_backup(str(database), str(backup_dir), now=T0 + step) for step in range(5)]
    real_scandir = os.scandir

    class Reversed:
        def __init__(self, path):
            self._iterator = real_scandir(path)

        def __enter__(self):
            return iter(list(self._iterator)[::-1])

        def __exit__(self, *exc):
            self._iterator.close()

    for scandir in (real_scandir, Reversed):
        monkeypatch.setattr(rotation.os, "scandir", scandir)
        monkeypatch.setattr(rotation, "MAX_SCAN_ENTRIES", 2)
        with pytest.raises(RotationError, match="not listed or pruned"):
            list_backups(str(backup_dir), str(database))
        with pytest.raises(RotationError, match="not listed or pruned"):
            prune_backups(str(backup_dir), str(database), DEFAULT_NAMING, RetentionPolicy(max_count=1))
        monkeypatch.setattr(rotation, "MAX_SCAN_ENTRIES", 5)  # at the cap: everything, sorted
        assert [b.path for b in list_backups(str(backup_dir), str(database))] == created
    assert all(os.path.isfile(path) for path in created)


# ------------------------------------------------------------------ pruning


def test_prune_deletes_the_oldest(database, backup_dir):
    created = [rotate_backup(str(database), str(backup_dir), now=T0 + step) for step in range(6)]
    result = prune_backups(str(backup_dir), str(database), DEFAULT_NAMING, RetentionPolicy(max_count=2))
    assert list(result.deleted) == created[:4]
    assert [b.path for b in result.kept] == [created[5], created[4]]
    assert result.failed == ()
    assert sorted(os.listdir(backup_dir)) == sorted(os.path.basename(path) for path in created[4:])


def test_prune_respects_the_size_limit_and_protection(database, backup_dir):
    size = database.stat().st_size
    created = [rotate_backup(str(database), str(backup_dir), now=T0 + step) for step in range(4)]
    policy = RetentionPolicy(max_count=None, max_total_bytes=2 * size)
    result = prune_backups(str(backup_dir), str(database), DEFAULT_NAMING, policy, protect=[created[0]])
    assert list(result.deleted) == created[1:3]
    assert {b.path for b in result.kept} == {created[0], created[3]}
    assert sum(b.size for b in result.kept) <= 2 * size


def test_prune_reports_failures(database, backup_dir, monkeypatch):
    created = [rotate_backup(str(database), str(backup_dir), now=T0 + step) for step in range(4)]
    real_remove = os.remove

    def selective(path):
        if path == created[0]:
            raise PermissionError(13, "Permission denied")
        if path == created[1]:
            real_remove(path)
            raise FileNotFoundError(2, "No such file")  # gone already: counts as deleted
        real_remove(path)

    monkeypatch.setattr(rotation.os, "remove", selective)
    result = prune_backups(str(backup_dir), str(database), DEFAULT_NAMING, RetentionPolicy(max_count=1))
    assert result.failed == ((created[0], "Permission denied"),)
    assert list(result.deleted) == created[1:3]


def test_prune_counts_only_size_drops_that_were_deleted(database, backup_dir, monkeypatch):
    size = database.stat().st_size
    created = [rotate_backup(str(database), str(backup_dir), now=T0 + step) for step in range(4)]
    policy = RetentionPolicy(max_count=None, max_total_bytes=size)
    assert policy.plan(list_backups(str(backup_dir), str(database), DEFAULT_NAMING)).size_dropped == set(created[:3])
    real_remove = os.remove

    def selective(path):
        if path == created[0]:
            raise PermissionError(13, "Permission denied")
        if path == created[1]:
            real_remove(path)
            raise FileNotFoundError(2, "No such file")  # gone already: counts as deleted
        real_remove(path)

    monkeypatch.setattr(rotation.os, "remove", selective)
    result = prune_backups(str(backup_dir), str(database), DEFAULT_NAMING, policy)
    assert result.failed == ((created[0], "Permission denied"),)
    assert list(result.deleted) == created[1:3]
    assert result.dropped_by_size == 2


def test_prune_reports_no_size_drops_when_every_delete_fails(database, backup_dir, monkeypatch):
    size = database.stat().st_size
    created = [rotate_backup(str(database), str(backup_dir), now=T0 + step) for step in range(3)]

    def refuse(path):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(rotation.os, "remove", refuse)
    policy = RetentionPolicy(max_count=None, max_total_bytes=size)
    result = prune_backups(str(backup_dir), str(database), DEFAULT_NAMING, policy)
    assert result.deleted == () and len(result.failed) == 2
    assert result.dropped_by_size == 0
    assert sorted(os.listdir(backup_dir)) == sorted(os.path.basename(path) for path in created)


def test_prune_never_follows_links_out_of_the_folder(database, backup_dir, monkeypatch):
    created = [rotate_backup(str(database), str(backup_dir), now=T0 + step) for step in range(3)]
    monkeypatch.setattr(rotation.os.path, "islink", lambda path: path == created[0])
    real_realpath = os.path.realpath

    def moved(path):
        if path == created[1]:
            return real_realpath(os.path.join(os.path.dirname(str(backup_dir)), "elsewhere", "x"))
        return real_realpath(path)

    monkeypatch.setattr(rotation.os.path, "realpath", moved)
    result = prune_backups(str(backup_dir), str(database), DEFAULT_NAMING, RetentionPolicy(max_count=1))
    assert result.failed == ((created[0], "is a link"), (created[1], "is outside the backup folder"))
    assert result.deleted == ()
    assert all(os.path.exists(path) for path in created)


def test_prune_needs_a_policy(backup_dir):
    with pytest.raises(TypeError):
        prune_backups(str(backup_dir), "db.bndb", DEFAULT_NAMING, None)  # type: ignore[arg-type]


def test_prune_missing_folder(tmp_path):
    result = prune_backups(str(tmp_path / "missing"), "db.bndb", DEFAULT_NAMING, RetentionPolicy())
    assert result.deleted == () and result.kept == () and result.failed == ()


# ------------------------------------------------------------- housekeeping


def test_stale_temporary_files_are_removed(tmp_path):
    old = tmp_path / (TEMP_PREFIX + "old" + TEMP_SUFFIX)
    fresh = tmp_path / (TEMP_PREFIX + "new" + TEMP_SUFFIX)
    bare = tmp_path / (TEMP_PREFIX + TEMP_SUFFIX)
    unrelated = tmp_path / "old.tmp"
    folder = tmp_path / (TEMP_PREFIX + "dir" + TEMP_SUFFIX)
    for path in (old, fresh, bare, unrelated):
        path.write_bytes(b"x")
    folder.mkdir()
    now = 2_000_000_000.0
    for path in (old, bare, unrelated, folder):
        os.utime(path, (now - 7200, now - 7200))
    os.utime(fresh, (now - 60, now - 60))
    assert remove_stale_temp_files(str(tmp_path), now) == [str(old)]
    assert fresh.exists() and bare.exists() and unrelated.exists() and folder.exists()
    assert remove_stale_temp_files(str(tmp_path), now, max_age=30) == [str(fresh)]


def test_stale_file_cleanup_edge_cases(tmp_path, monkeypatch):
    assert remove_stale_temp_files(str(tmp_path / "missing"), 0.0) == []
    with pytest.raises(TypeError):
        remove_stale_temp_files(str(tmp_path), "now")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        remove_stale_temp_files(str(tmp_path), float("nan"))
    stale = tmp_path / (TEMP_PREFIX + "x" + TEMP_SUFFIX)
    stale.write_bytes(b"x")
    os.utime(stale, (0, 0))

    def denied(path):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(rotation.os, "remove", denied)
    assert remove_stale_temp_files(str(tmp_path), 10_000.0) == []
    monkeypatch.undo()
    for index in range(3):
        (tmp_path / f"{TEMP_PREFIX}{index}{TEMP_SUFFIX}").write_bytes(b"x")
        os.utime(tmp_path / f"{TEMP_PREFIX}{index}{TEMP_SUFFIX}", (0, 0))
    monkeypatch.setattr(rotation, "MAX_SCAN_ENTRIES", 1)
    assert remove_stale_temp_files(str(tmp_path), 10_000.0) == []  # over the cap: nothing is deleted
    assert stale.exists() and all((tmp_path / f"{TEMP_PREFIX}{index}{TEMP_SUFFIX}").exists() for index in range(3))
    monkeypatch.setattr(rotation, "MAX_SCAN_ENTRIES", 4)  # at the cap: all of them, in sorted order
    assert remove_stale_temp_files(str(tmp_path), 10_000.0) == sorted(
        [str(stale)] + [str(tmp_path / f"{TEMP_PREFIX}{index}{TEMP_SUFFIX}") for index in range(3)]
    )


def test_database_footprint_counts_the_write_ahead_log(database):
    size = database.stat().st_size
    old = 1_700_000_000.0
    os.utime(database, (old, old))
    assert rotation.database_footprint(str(database)) == (size, old)  # no log: the database alone
    wal = database.parent / (database.name + "-wal")
    wal.write_bytes(b"\x00" * 5000)
    os.utime(wal, (old + 60, old + 60))
    assert rotation.database_footprint(str(database)) == (size + 5000, old + 60)
    os.utime(wal, (old - 60, old - 60))
    assert rotation.database_footprint(str(database))[1] == old  # the later of the two times
    wal.unlink()
    wal.mkdir()  # not a file: ignored
    assert rotation.database_footprint(str(database)) == (size, old)
    with pytest.raises(OSError):
        rotation.database_footprint(str(database.parent / "missing.bndb"))


def test_the_free_space_check_counts_the_write_ahead_log(database, backup_dir, monkeypatch):
    size = database.stat().st_size
    (database.parent / (database.name + "-wal")).write_bytes(b"\x00" * 50_000)
    usage = type("Usage", (), {"free": size + 1000 + 25_000})
    monkeypatch.setattr(rotation.shutil, "disk_usage", lambda path: usage)
    with pytest.raises(rotation.InsufficientSpace):  # the database fits, the database with its log does not
        rotate_backup(str(database), str(backup_dir), now=T0, min_free=1000)
    assert leftovers(backup_dir) == []


def test_backup_info_from_listing_is_validated(database, backup_dir):
    path = rotate_backup(str(database), str(backup_dir), now=T0)
    (info,) = list_backups(str(backup_dir), str(database))
    assert info == BackupInfo(path, database.stat().st_size, round(T0, 3))
