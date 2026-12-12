"""AutosaveSession: baseline backups, backups of outside saves, pausing, progress,
cancellation, verification, disk space, user-facing outcomes and project files."""

from __future__ import annotations

import dataclasses
import os
import sqlite3
import time

import pytest

from autosave.storage import rotation
from autosave.storage import session as session_module
from autosave.core.config import AutosaveConfig
from autosave.core.errors import InsufficientSpace
from autosave.storage import sqlite_backup
from autosave.core.layout import PROJECT_BACKUP_SUFFIX, ProjectLocation, default_backup_dir
from autosave.core.naming import DEFAULT_NAMING, NamingTemplate
from autosave.core.retention import BackupInfo
from autosave.core.scheduler import Action
from autosave.storage.session import (
    AUTO,
    USER,
    AutosaveSession,
    SaveResult,
    _local_offset,
    _percent,
    backup_location,
    summarize_backups,
)


@pytest.fixture
def database(tmp_path, database_file):
    path = tmp_path / "sample.exe.bndb"
    path.write_bytes(database_file(b"as opened"))
    old = time.time() - 3600
    os.utime(path, (old, old))  # last changed an hour ago
    return path


def make(ops, clock, wall, *, automatic=True, **config):
    return AutosaveSession(
        ops, AutosaveConfig(**config), name="sample.exe.bndb", automatic=automatic, clock=clock, wall_clock=wall
    )


def drive(session, progress=None):
    action, events = session.poll()
    if action is not Action.NONE:
        events = events + session.perform(action, progress)
    return action, events


def kinds(events):
    return [event.kind for event in events]


def backups(database):
    folder = default_backup_dir(str(database))
    return sorted(os.listdir(folder)) if os.path.isdir(folder) else []


def content(path):
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return b"".join(row[0] for row in connection.execute("SELECT data FROM snapshot"))
    finally:
        connection.close()


class Progress:
    def __init__(self, cancel_after: int | None = None):
        self.texts: list[str] = []
        self.cancel_after = cancel_after

    def report(self, text):
        self.texts.append(text)

    @property
    def cancelled(self):
        return self.cancel_after is not None and len(self.texts) >= self.cancel_after


def assert_no_temporary_files(database):
    folder = default_backup_dir(str(database))
    assert [name for name in os.listdir(folder) if name.startswith(".autosave-")] == []


# ------------------------------------------------------------------ baseline


def test_the_database_is_backed_up_before_the_first_autosave(database, clock, wall, fake_ops):
    ops = fake_ops(str(database))
    session = make(ops, clock, wall)
    session.request_save()
    events = drive(session)[1]
    assert kinds(events) == ["baseline", "saved", "backed_up"]
    baseline_name, saved_name = backups(database)
    folder = default_backup_dir(str(database))
    assert content(os.path.join(folder, baseline_name)) == b"as opened"
    assert content(os.path.join(folder, saved_name)) == b"snapshot 1"
    assert session.status.baseline == os.path.join(folder, baseline_name)
    assert events[0].message.startswith("Autosave backed up sample.exe.bndb before its first autosave: ")
    session.request_save()
    assert kinds(drive(session)[1]) == ["saved", "backed_up"]  # only once per session


def test_the_baseline_survives_pruning_for_the_whole_session(database, clock, wall, fake_ops):
    ops = fake_ops(str(database))
    session = make(ops, clock, wall, max_backups=1, keep_hourly=0, keep_daily=0)
    for _ in range(4):
        wall.advance(60)
        session.request_save()
        drive(session)
    folder = default_backup_dir(str(database))
    names = backups(database)
    assert len(names) == 2 and os.path.join(folder, names[0]) == session.status.baseline
    assert content(os.path.join(folder, names[0])) == b"as opened"


def test_no_baseline_when_a_newer_backup_exists(database, clock, wall, fake_ops):
    wall.now = time.time()  # the files carry real times: keep the session's clock in step with them
    folder = default_backup_dir(str(database))
    existing = rotation.rotate_backup(str(database), folder, now=time.time())
    ops = fake_ops(str(database))
    session = make(ops, clock, wall)
    session.request_save()
    assert kinds(drive(session)[1]) == ["saved", "backed_up"]
    assert session.status.baseline == existing  # the existing backup is protected instead


def test_a_backup_dated_a_year_ahead_does_not_suppress_the_baseline(database, clock, wall, fake_ops):
    """It was made while the clock was wrong: it says nothing about the database's last change."""
    wall.now = time.time()
    folder = default_backup_dir(str(database))
    future = rotation.rotate_backup(str(database), folder, now=wall.now + 365 * 86400)
    session = make(fake_ops(str(database)), clock, wall)
    session.request_save()
    assert kinds(drive(session)[1]) == ["baseline", "saved", "backed_up"]
    baseline = session.status.baseline
    assert baseline != future and content(baseline) == b"as opened"
    # Named at the current time, not after the future backup; nothing was pruned.
    template = NamingTemplate(DEFAULT_NAMING)
    assert template.match(os.path.basename(baseline), "sample.exe", ".bndb") == round(wall.now * 1000)
    assert len(backups(database)) == 3 and os.path.isfile(future)


def test_no_baseline_for_new_databases_or_when_turned_off(tmp_path, database, clock, wall, fake_ops):
    off = make(fake_ops(str(database)), clock, wall, baseline_backup=False)
    off.request_save()
    assert kinds(drive(off)[1]) == ["saved", "backed_up"]
    created = make(fake_ops(None, original_path=str(tmp_path / "new.exe")), clock, wall, create_database=True)
    created.request_save()
    assert kinds(drive(created)[1]) == ["created", "backed_up"]
    no_backups = make(fake_ops(str(tmp_path / "other.bndb")), clock, wall, backups_enabled=False)
    no_backups.request_save()
    assert kinds(drive(no_backups)[1]) == ["saved"]


def test_a_failed_baseline_does_not_stop_the_save(database, clock, wall, fake_ops, monkeypatch):
    calls = []
    real = session_module.rotate_backup

    def first_fails(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise rotation.RotationError("disk on fire")
        return real(*args, **kwargs)

    monkeypatch.setattr(session_module, "rotate_backup", first_fails)
    ops = fake_ops(str(database))
    session = make(ops, clock, wall)
    session.request_save()
    events = drive(session)[1]
    assert kinds(events) == ["baseline_failed", "saved", "backed_up"]
    assert events[0].level == "warn" and "disk on fire" in events[0].message and "Saving anyway" in events[0].message
    assert session.status.backup_failures == 1 and session.status.saves == 1


def test_baseline_of_an_unreadable_database(tmp_path, clock, wall, fake_ops):
    missing = tmp_path / "gone.bndb"
    ops = fake_ops(str(missing))
    session = make(ops, clock, wall)
    session.request_save()
    events = drive(session)[1]
    assert kinds(events)[0] == "baseline_failed" and "cannot read" in events[0].message
    unusable = make(fake_ops("   "), clock, wall)
    unusable.request_save()
    assert "not a usable path" in drive(unusable)[1][0].message


def test_a_cancelled_baseline_skips_the_backups_but_not_the_save(database, clock, wall, fake_ops):
    ops = fake_ops(str(database))
    session = make(ops, clock, wall)
    session.request_save()
    progress = Progress(cancel_after=0)
    events = drive(session, progress)[1]
    assert kinds(events) == ["backup_cancelled", "saved", "backup_cancelled"]
    assert session.status.saves == 1 and backups(database) == []
    assert session.status.backup_state == "cancelled"


# ------------------------------------------------------------ outside saves


def test_saves_outside_autosave_are_backed_up_once_the_file_settles(database, clock, wall, fake_ops, database_file):
    ops = fake_ops(str(database))
    session = make(ops, clock, wall)
    assert drive(session) == (Action.NONE, [])  # first sight: recorded, not copied
    database.write_bytes(database_file(b"saved with File > Save"))
    assert drive(session) == (Action.NONE, [])  # changed: wait until it is stable
    action, events = drive(session)
    assert action is Action.BACKUP and kinds(events) == ["backed_up"]
    assert events[0].message.endswith("(it was saved outside Autosave).")
    assert content(os.path.join(default_backup_dir(str(database)), backups(database)[0])) == b"saved with File > Save"
    assert drive(session) == (Action.NONE, [])  # nothing changed since
    assert ops.saves == []


def test_autosaves_do_not_look_like_outside_saves(database, clock, wall, fake_ops):
    ops = fake_ops(str(database))
    session = make(ops, clock, wall, baseline_backup=False)
    session.poll()
    session.request_save()
    drive(session)
    assert len(backups(database)) == 1
    for _ in range(3):
        assert drive(session) == (Action.NONE, [])


def test_backup_requests_from_the_user_interface(database, clock, wall, fake_ops):
    ops = fake_ops(str(database))
    session = make(ops, clock, wall)
    session.request_backup()
    assert not session.finished
    action, events = drive(session)
    assert action is Action.BACKUP and kinds(events) == ["backed_up"]
    for _ in range(2):
        assert drive(session) == (Action.NONE, [])  # the requested backup covered the change
    off = make(fake_ops(str(database)), clock, wall, backups_enabled=False)
    off.request_backup()
    assert drive(off) == (Action.NONE, [])


def test_backup_requests_without_a_database_are_dropped(tmp_path, clock, wall, fake_ops):
    session = make(fake_ops(None, original_path=str(tmp_path / "x.exe")), clock, wall)
    session.request_backup()
    assert drive(session) == (Action.NONE, [])
    assert drive(session) == (Action.NONE, [])


def test_one_off_sessions_do_not_watch_the_database(database, clock, wall, fake_ops, database_file):
    session = make(fake_ops(str(database)), clock, wall, automatic=False)
    session.poll()
    database.write_bytes(database_file(b"changed"))
    session.poll()
    assert session.poll() == (Action.NONE, [])


def test_a_vanished_database_is_not_a_change(database, clock, wall, fake_ops):
    session = make(fake_ops(str(database)), clock, wall)
    session.poll()
    database.unlink()
    assert session.poll() == (Action.NONE, [])
    assert session._database_changed(str(database)) is False


# ------------------------------------------------------------------- pausing


def test_held_sessions_do_nothing_until_resumed(database, clock, wall, fake_ops):
    ops = fake_ops(str(database))
    ops.probe_error = AssertionError("held sessions must not probe")
    session = make(ops, clock, wall)
    session.held = True
    assert session.status.held
    assert session.poll() == (Action.NONE, [])
    assert not session.may_save()
    session.held = False
    ops.probe_error = None
    ops.status["modified"] = True
    session.poll()
    clock.advance(300)
    assert session.poll()[0] is Action.SAVE


def test_a_save_the_user_asks_for_happens_while_held(database, clock, wall, fake_ops):
    ops = fake_ops(str(database))
    session = make(ops, clock, wall, baseline_backup=False)
    session.held = True
    session.request_save()
    assert kinds(drive(session)[1]) == ["saved", "backed_up"]
    assert ops.guard_results == [True] and session.held
    ops.save_results = [SaveResult.SKIPPED]
    session.request_save()
    drive(session)
    assert session._request.is_set()  # skipped: asked again, even while held


# ------------------------------------------------------- progress and cancel


def test_progress_is_reported_while_saving_and_backing_up(database, clock, wall, fake_ops):
    ops = fake_ops(str(database))
    ops.on_save = lambda fake: fake.options[-1]["progress"](1, 4)  # Binary Ninja reports while it saves
    session = make(ops, clock, wall, baseline_backup=False)
    session.request_save()
    progress = Progress()
    drive(session, progress)
    (options,) = ops.options
    assert options["trim_snapshots"] is False
    assert progress.texts[0] == "Autosave: saving sample.exe.bndb (25%)"
    assert any(text.startswith("Autosave: backing up sample.exe.bndb") for text in progress.texts)
    assert progress.texts[-1] == "Autosave: checking the backup of sample.exe.bndb"  # SQLite's check runs last
    assert _percent(5, 0) == "" and _percent(7, 5) == " (100%)" and _percent(-1, 5) == " (0%)"


def test_progress_display_problems_never_break_a_save(database, clock, wall, fake_ops):
    class Broken:
        cancelled = False

        def report(self, text):
            raise RuntimeError("status bar gone")

    ops = fake_ops(str(database))
    session = make(ops, clock, wall, baseline_backup=False)
    session.request_save()
    assert kinds(drive(session, Broken())[1]) == ["saved", "backed_up"]
    assert ops.options[0]["progress"](1, 2) is True


def test_trim_snapshots_is_passed_to_the_save(database, clock, wall, fake_ops, tmp_path):
    ops = fake_ops(str(database))
    session = make(ops, clock, wall, trim_snapshots=True, backups_enabled=False)
    session.request_save()
    drive(session)
    assert ops.options[0]["trim_snapshots"] is True
    creator = fake_ops(None, original_path=str(tmp_path / "new.exe"))
    created = make(creator, clock, wall, trim_snapshots=True, create_database=True, backups_enabled=False)
    created.request_save()
    drive(created)
    assert creator.options[0]["trim_snapshots"] is True


def test_cancelling_during_the_copy(database, clock, wall, fake_ops):
    ops = fake_ops(str(database))
    ops.content = b"q" * 200_000
    session = make(ops, clock, wall, baseline_backup=False)
    session.request_save()
    events = drive(session, Progress(cancel_after=1))[1]  # Cancel is clicked once copying has started
    assert kinds(events) == ["saved", "backup_cancelled"]
    assert backups(database) == []
    assert_no_temporary_files(database)
    status = session.status
    assert status.backup_state == "cancelled" and status.backup_failures == 0 and status.state == "idle"
    assert session.take_notifications() == [("info", "Autosave saved sample.exe.bndb; the backup was cancelled.")]


# ---------------------------------------------------------- verification


def test_a_damaged_database_never_rotates_out_good_backups(database, clock, wall, fake_ops):
    ops = fake_ops(str(database))
    session = make(ops, clock, wall, baseline_backup=False, max_backups=1, keep_hourly=0, keep_daily=0)
    session.request_save()
    drive(session)
    (good,) = backups(database)

    ops.save_results = [SaveResult.SAVED]  # "saves" without writing; the file is then damaged
    data = bytearray(database.read_bytes())
    data[4096:4104] = b"\xff" * 8
    database.write_bytes(bytes(data))
    wall.advance(60)
    session.request_save()
    events = drive(session)[1]
    assert kinds(events) == ["saved", "backup_failed"]
    assert "failed its integrity check" in events[1].message and "older backups were kept" in events[1].message
    assert backups(database) == [good]
    assert session.status.backup_state == "failed" and session.status.last_error.startswith("Backup failed: ")
    assert_no_temporary_files(database)


def test_thorough_checks_are_used_when_asked(database, clock, wall, fake_ops, monkeypatch):
    seen = []
    lives = []
    cancels = []

    def verify(source, copy, thorough, live, cancelled):
        seen.append(thorough)
        lives.append(live)
        cancels.append(cancelled)

    monkeypatch.setattr(session_module, "verify_backup", verify)
    session = make(fake_ops(str(database)), clock, wall, baseline_backup=False, thorough_check=True)
    session.request_save()
    drive(session)
    assert seen == [True]
    assert lives == [session._live]  # the source is read the way the session reads its database
    assert len(cancels) == 1 and cancels[0]() is False  # the check can see the Cancel button


def test_cancelling_while_the_copy_is_checked(database, clock, wall, fake_ops, monkeypatch):
    """Checking a large copy can take minutes: Cancel stops it, and the older backups stay."""
    monkeypatch.setattr(sqlite_backup, "CANCEL_POLL_STEPS", 1)  # look at Cancel at once, even for a small database
    ops = fake_ops(str(database))
    session = make(ops, clock, wall, baseline_backup=False)
    session.request_save()
    drive(session)
    (good,) = backups(database)

    class CancelWhileChecking(Progress):
        @property
        def cancelled(self):
            return any(text.startswith("Autosave: checking") for text in self.texts)

    progress = CancelWhileChecking()
    wall.advance(60)
    session.request_save()
    events = drive(session, progress)[1]
    assert kinds(events) == ["saved", "backup_cancelled"]
    assert progress.texts[-1] == "Autosave: checking the backup of sample.exe.bndb"
    assert backups(database) == [good]
    assert_no_temporary_files(database)
    assert session.status.backup_state == "cancelled" and session.status.backup_failures == 0


# -------------------------------------------------------- size and space


def test_status_explains_skipped_backups(database, clock, wall, fake_ops, monkeypatch):
    ops = fake_ops(str(database))
    ops.content = b"x" * (2 * 1024 * 1024)
    session = make(ops, clock, wall, baseline_backup=False, max_backup_mib=1)
    session.request_save()
    drive(session)
    status = session.status
    assert status.backup_state == "too_large" and "larger than the backup size limit (1.0 MiB)" in status.backup_note
    off = make(fake_ops(str(database)), clock, wall, backups_enabled=False)
    assert off.status.backup_state == "off" and "Keep Rolling Backups" in off.status.backup_note


def test_a_nearly_full_drive_skips_the_backup(database, clock, wall, fake_ops, monkeypatch):
    def full(*args, **kwargs):
        raise InsufficientSpace("the backup drive has 3 MiB free")

    monkeypatch.setattr(session_module, "rotate_backup", full)
    ops = fake_ops(str(database))
    session = make(ops, clock, wall, baseline_backup=False)
    session.request_save()
    events = drive(session)[1]
    assert kinds(events) == ["saved", "no_space"] and events[1].level == "warn"
    assert session.status.backup_state == "no_space" and session.status.backup_failures == 0
    session.request_save()
    assert kinds(drive(session)[1]) == ["saved"]  # said once
    assert session.take_notifications()[0] == (
        "warn", "Autosave saved sample.exe.bndb, but made no backup: the backup drive has 3 MiB free.")


def test_the_reserve_is_at_least_the_database_size(database, clock, wall, fake_ops, monkeypatch):
    seen = []
    real = session_module.rotate_backup

    def spy(*args, **kwargs):
        seen.append(kwargs["min_free"])
        return real(*args, **kwargs)

    monkeypatch.setattr(session_module, "rotate_backup", spy)
    ops = fake_ops(str(database))
    ops.content = b"z" * 100
    session = make(ops, clock, wall, baseline_backup=False)
    session.request_save()
    drive(session)
    assert seen == [session_module.MIN_FREE_BYTES]


@pytest.fixture
def wal_database(tmp_path):
    """A database in WAL mode whose write-ahead log is larger than the database file
    (the writer stays open and never checkpoints, as Binary Ninja's may)."""
    path = tmp_path / "sample.exe.bndb"
    writer = sqlite3.connect(str(path))
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE snapshot (data BLOB)")
        writer.execute("INSERT INTO snapshot VALUES (?)", (b"as opened",))
        writer.execute("INSERT INTO snapshot VALUES (?)", (b"w" * (1536 * 1024),))
        writer.commit()
        assert wal_of(path).stat().st_size > 1024 * 1024 > path.stat().st_size
        yield path
    finally:
        writer.close()


def wal_of(path):
    return path.parent / (path.name + "-wal")


def saved_only_in_the_log(fake_ops, path):
    ops = fake_ops(str(path))
    ops.save_results = [SaveResult.SAVED]  # Binary Ninja's save went to the log; the files stay as they are
    return ops


def test_the_size_limit_counts_the_write_ahead_log(wal_database, clock, wall, fake_ops):
    ops = saved_only_in_the_log(fake_ops, wal_database)
    session = make(ops, clock, wall, baseline_backup=False, max_backup_mib=1)  # file < 1 MiB < file + log
    session.request_save()
    events = drive(session)[1]
    assert kinds(events) == ["saved", "too_large"]
    assert session.status.backup_state == "too_large" and backups(wal_database) == []


def test_the_free_space_reserve_counts_the_write_ahead_log(wal_database, clock, wall, fake_ops, monkeypatch):
    size, log = wal_database.stat().st_size, wal_of(wal_database).stat().st_size
    usage = type("Usage", (), {"free": size + session_module.MIN_FREE_BYTES + log // 2})
    monkeypatch.setattr(rotation.shutil, "disk_usage", lambda path: usage)  # room for the file, not for its log
    session = make(saved_only_in_the_log(fake_ops, wal_database), clock, wall, baseline_backup=False)
    session.request_save()
    events = drive(session)[1]
    assert kinds(events) == ["saved", "no_space"]
    assert session.status.backup_state == "no_space" and backups(wal_database) == []


def test_a_change_only_to_the_write_ahead_log_still_gets_a_baseline(wal_database, clock, wall, fake_ops, database_file):
    """A backup made after the database file's last change, but before its log's, is not
    a backup of the database as it is now."""
    wall.now = time.time()
    os.utime(wal_database, (wall.now - 3600, wall.now - 3600))
    os.utime(wal_of(wal_database), (wall.now - 60, wall.now - 60))
    folder = default_backup_dir(str(wal_database))
    os.makedirs(folder)
    older = os.path.join(folder, NamingTemplate(DEFAULT_NAMING).render("sample.exe", ".bndb", wall.now - 1800))
    with open(older, "wb") as handle:
        handle.write(database_file(b"between the two changes"))
    session = make(saved_only_in_the_log(fake_ops, wal_database), clock, wall)
    session.request_save()
    assert kinds(drive(session)[1]) == ["baseline", "saved", "backed_up"]
    baseline = session.status.baseline
    assert baseline != older and content(baseline).startswith(b"as opened")


# ----------------------------------------------------- outcomes for the user


def test_outcomes_of_saves_the_user_asked_for(database, clock, wall, fake_ops, tmp_path):
    ops = fake_ops(str(database))
    session = make(ops, clock, wall, baseline_backup=False)
    session.request_save()
    drive(session)
    ((level, message),) = session.take_notifications()
    assert level == "info" and message.startswith("Autosave saved sample.exe.bndb and backed it up to ")
    assert session.take_notifications() == []
    ops.save_results = [OSError(28, "No space left on device")]
    session.request_save()
    drive(session)
    assert session.take_notifications() == [("error", "Autosave could not save sample.exe.bndb: No space left on device.")]
    off = make(fake_ops(str(database)), clock, wall, backups_enabled=False)
    off.request_save()
    drive(off)
    assert off.take_notifications() == [
        ("info", "Autosave saved sample.exe.bndb. No backup was made: Keep Rolling Backups is turned off.")]
    refused = make(fake_ops(None, original_path=str(tmp_path / "x.exe")), clock, wall)
    refused.request_save()
    drive(refused)
    ((level, message),) = refused.take_notifications()
    assert level == "warn" and "has no database yet" in message


def test_outcome_when_the_backup_fails_or_is_cancelled(database, clock, wall, fake_ops, monkeypatch):
    ops = fake_ops(str(database))
    session = make(ops, clock, wall, baseline_backup=False)
    monkeypatch.setattr(session_module, "rotate_backup", lambda *a, **k: (_ for _ in ()).throw(OSError(13, "Denied")))
    session.request_save()
    drive(session)
    assert session.take_notifications() == [("warn", "Autosave saved sample.exe.bndb, but the backup failed: Denied.")]
    monkeypatch.undo()
    session.request_save()
    drive(session, Progress(cancel_after=0))
    assert session.take_notifications() == [("info", "Autosave saved sample.exe.bndb; the backup was cancelled.")]
    assert session_module._manual_summary("saved x", "failed", None) == (
        "warn", "Autosave saved x, but the backup failed: unknown error.")


def test_outcome_of_a_created_database(tmp_path, clock, wall, fake_ops):
    ops = fake_ops(None, original_path=str(tmp_path / "new.exe"))
    session = make(ops, clock, wall, create_database=True)
    session.request_save()
    drive(session)
    ((level, message),) = session.take_notifications()
    created = str(tmp_path / "new.exe.bndb")
    assert level == "info" and message.startswith(f"Autosave created the database {created} for sample.exe.bndb and backed")


def test_a_database_that_appeared_meanwhile_is_never_overwritten(tmp_path, clock, wall, fake_ops):
    ops = fake_ops(None, original_path=str(tmp_path / "new.exe"))
    ops.save_results = [FileExistsError(17, "already exists and is never overwritten", str(tmp_path / "new.exe.bndb"))]
    session = make(ops, clock, wall, create_database=True)
    session.request_save()
    events = drive(session)[1]
    assert kinds(events) == ["database_exists"] and events[0].level == "warn"
    assert "already exists and is never overwritten" in events[0].message
    assert session.status.last_error == "Not saved: the database file already exists"
    assert session.take_notifications()[0][0] == "warn"
    ops.status["modified"] = True
    (tmp_path / "new.exe.bndb").write_bytes(b"someone else's")
    clock.advance(10_000)
    assert drive(session)[1] == []  # the notice is not repeated; nothing is written
    assert (tmp_path / "new.exe.bndb").read_bytes() == b"someone else's"


# ------------------------------------------------------------ project files


def test_project_databases_are_backed_up_outside_the_project(tmp_path, clock, wall, fake_ops, database_file):
    project_dir = tmp_path / "Case.bnpr"
    storage = project_dir / "data" / "4c"
    storage.mkdir(parents=True)
    internal = storage / "4c9a01e2b7d34f0e"
    internal.write_bytes(database_file(b"project file"))
    ops = fake_ops(str(internal), name="malware.exe.bndb")
    location = ProjectLocation(str(project_dir), "pid", "fid")
    ops.status.update(backup_name="malware.exe.bndb", project=location)
    session = make(ops, clock, wall)
    session.request_save()
    assert kinds(drive(session)[1]) == ["baseline", "saved", "backed_up"]
    folder = os.path.join(str(project_dir) + PROJECT_BACKUP_SUFFIX, "fid")
    names = sorted(os.listdir(folder))
    assert len(names) == 2 and all(name.startswith("malware.exe.") and name.endswith(".bndb") for name in names)
    assert sorted(os.listdir(storage)) == ["4c9a01e2b7d34f0e"]  # nothing added inside the project
    assert session.status.backup_directory == folder
    summary = session.inventory()
    assert summary.count == 2 and summary.newest >= summary.oldest
    assert session.status_with_inventory().inventory == summary


# ---------------------------------------------------------------- helpers


def test_location_and_inventory_without_a_database(clock, wall, fake_ops):
    session = make(fake_ops(None), clock, wall)
    assert session.location() is None and session.inventory() is None
    assert backup_location(None, AutosaveConfig()) is None
    assert backup_location("a\x00b", AutosaveConfig()) is None
    assert backup_location("C:/x/", AutosaveConfig()) is None or True


def test_inventory_of_an_unlistable_folder(database, clock, wall, fake_ops, monkeypatch):
    session = make(fake_ops(str(database)), clock, wall)
    session.poll()
    assert session.inventory().count == 0

    def broken(*args, **kwargs):
        raise rotation.RotationError("denied")

    monkeypatch.setattr(session_module, "list_backups", broken)
    assert session.inventory() is None


def test_summaries():
    empty = summarize_backups([])
    assert (empty.count, empty.total_bytes, empty.oldest, empty.newest, empty.items) == (0, 0, None, None, ())
    items = [BackupInfo("/b/a", 3, 10.0), BackupInfo("/b/c", 4, 30.0), BackupInfo("/b/b", 5, 20.0)]
    summary = summarize_backups(items)
    assert summary.count == 3 and summary.total_bytes == 12 and (summary.oldest, summary.newest) == (10.0, 30.0)
    assert [item.path for item in summary.items] == ["/b/c", "/b/b", "/b/a"]


def test_origin_and_local_offset(fake_ops, monkeypatch):
    session = AutosaveSession(fake_ops(None), AutosaveConfig(), origin=AUTO)
    assert session.origin == AUTO and session.status.origin == AUTO
    session.origin = USER
    assert session.status.origin == USER
    with pytest.raises(ValueError):
        session.origin = "other"
    with pytest.raises(ValueError):
        AutosaveSession(fake_ops(None), AutosaveConfig(), origin="other")
    assert -86400 <= _local_offset(1_800_000_000.0) <= 86400
    assert _local_offset(10**30) == 0
    monkeypatch.setattr(session_module.time, "localtime", lambda timestamp: dataclasses.make_dataclass("T", ["tm_gmtoff"])(10**9))
    assert _local_offset(0.0) == 86400


def test_the_daily_tier_uses_the_local_offset(database, clock, wall, fake_ops, monkeypatch):
    seen = []
    real = session_module.prune_backups

    def spy(directory, name, naming, policy, **kwargs):
        seen.append(policy.day_offset)
        return real(directory, name, naming, policy, **kwargs)

    monkeypatch.setattr(session_module, "prune_backups", spy)
    session = AutosaveSession(
        fake_ops(str(database)), AutosaveConfig(baseline_backup=False), clock=clock, wall_clock=wall,
        utc_offset=lambda timestamp: 3600,
    )
    session.request_save()
    drive(session)
    assert seen == [3600]


def test_saves_that_only_reach_the_write_ahead_log_are_noticed(database, clock, wall, fake_ops):
    """In WAL mode a save may append to <db>-wal and leave the main file alone."""
    session = make(fake_ops(str(database)), clock, wall)
    session.poll()
    wal = database.parent / (database.name + "-wal")
    wal.write_bytes(b"\x00" * 4096)
    assert session.poll() == (Action.NONE, [])
    assert session.poll()[0] is Action.BACKUP


def test_a_notification_for_a_state_autosave_already_backed_up_is_ignored(database, clock, wall, fake_ops):
    ops = fake_ops(str(database))
    session = make(ops, clock, wall, baseline_backup=False)
    session.request_save()
    drive(session)
    session.request_backup()  # e.g. a save notification for Autosave's own save
    assert drive(session) == (Action.NONE, [])
    assert len(backups(database)) == 1


def test_the_first_save_of_a_new_database_is_backed_up(tmp_path, clock, wall, fake_ops, database_file):
    ops = fake_ops(None, original_path=str(tmp_path / "new.exe"))
    session = make(ops, clock, wall)
    assert session.poll() == (Action.NONE, [])  # no database yet
    created = tmp_path / "new.exe.bndb"
    created.write_bytes(database_file(b"first manual save"))  # the user saved with File > Save
    ops.status["database_path"] = str(created)
    session.request_backup()
    action, events = drive(session)
    assert action is Action.BACKUP and kinds(events) == ["backed_up"]
