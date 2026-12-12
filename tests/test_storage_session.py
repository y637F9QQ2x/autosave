"""AutosaveSession: polling, saving, database creation, backups and their failures."""

from __future__ import annotations

import os

import pytest

from autosave.storage import session as session_module
from autosave.core.config import AutosaveConfig
from autosave.core.errors import RotationError, SchedulerError
from autosave.core.layout import default_backup_dir
from autosave.core.naming import DEFAULT_NAMING, NamingTemplate
from autosave.storage.rotation import PruneResult, discard_backup
from autosave.core.scheduler import Action, State
from autosave.storage.session import (
    CLOSING,
    PROBE_FAILURE_LIMIT,
    AutosaveSession,
    SaveResult,
    SessionEvent,
    ViewStatus,
    describe_error,
    reason_notice,
)

MIB = 1024 * 1024


@pytest.fixture
def database(tmp_path, database_file):
    path = tmp_path / "sample.exe.bndb"
    path.write_bytes(database_file(b"initial"))
    return path


def make(ops, clock, wall, *, automatic=True, **config):
    # The baseline backup before the first autosave has its own tests below; the
    # others look at one save at a time.
    config.setdefault("baseline_backup", False)
    return AutosaveSession(
        ops, AutosaveConfig(**config), name="sample.exe.bndb", automatic=automatic, clock=clock, wall_clock=wall
    )


def drive(session):
    action, events = session.poll()
    if action is not Action.NONE:
        events = events + session.perform(action)
    return action, events


def kinds(events):
    return [event.kind for event in events]


def backup_names(database):
    folder = default_backup_dir(str(database))
    return sorted(os.listdir(folder)) if os.path.isdir(folder) else []


def test_full_cycle_saves_and_backs_up(database, clock, wall, fake_ops, database_content):
    ops = fake_ops(str(database))
    session = make(ops, clock, wall)
    assert session.poll() == (Action.NONE, [])
    ops.status["modified"] = True
    assert session.poll() == (Action.NONE, [])
    assert session.status.state == "waiting" and session.status.seconds_until_save == 300.0
    clock.advance(299)
    assert session.poll() == (Action.NONE, [])
    clock.advance(1)
    action, events = session.poll()
    assert action is Action.SAVE and events == []
    events = session.perform(action)
    assert kinds(events) == ["saved", "backed_up"]
    assert events[0] == SessionEvent("info", "saved", "Autosave saved sample.exe.bndb.")
    expected = NamingTemplate(DEFAULT_NAMING).render("sample.exe", ".bndb", wall.now)
    assert backup_names(database) == [expected]
    backup = os.path.join(default_backup_dir(str(database)), expected)
    assert database_content(backup) == database_content(database)  # the backup is the saved database
    assert b"snapshot 1" in open(backup, "rb").read()
    status = session.status
    assert status.saves == 1 and status.backups == 1 and status.last_backup == backup
    assert status.last_save == wall.now and status.state == "idle" and status.last_error is None
    assert status.database_path == str(database)
    assert status.backup_directory == default_backup_dir(str(database))
    assert ops.guard_results == [True]
    clock.advance(10_000)
    assert session.poll() == (Action.NONE, [])  # the save cleared the modified flag


def test_idle_files_are_never_saved(database, clock, wall, fake_ops):
    ops = fake_ops(str(database))
    session = make(ops, clock, wall)
    for _ in range(500):
        clock.advance(60)
        assert drive(session) == (Action.NONE, [])
    assert ops.saves == []


def test_changes_after_a_save_start_a_new_cycle(database, clock, wall, fake_ops):
    ops = fake_ops(str(database))
    session = make(ops, clock, wall, interval=60)
    ops.status["modified"] = True
    session.poll()
    clock.advance(60)
    assert drive(session)[0] is Action.SAVE
    ops.status["modified"] = True  # the user kept working
    session.poll()
    assert session.status.state == "waiting" and session.status.seconds_until_save == 60.0
    clock.advance(59)
    assert drive(session)[0] is Action.NONE
    clock.advance(1)
    assert drive(session)[0] is Action.SAVE
    assert len(ops.saves) == 2


def test_saves_are_postponed_while_analysis_runs(database, clock, wall, fake_ops):
    ops = fake_ops(str(database))
    session = make(ops, clock, wall, interval=60, max_defer=0)
    ops.status.update(modified=True, busy=True)
    session.poll()
    clock.advance(60)
    action, events = session.poll()
    assert action is Action.NONE
    assert events == [
        SessionEvent("info", "deferred", "Autosave postponed saving sample.exe.bndb while analysis is running.")
    ]
    for _ in range(5):
        clock.advance(200)
        assert drive(session) == (Action.NONE, [])  # reported once per cycle only
    assert session.status.deferrals == 6
    ops.status["busy"] = False
    clock.advance(200)
    assert drive(session)[0] is Action.SAVE
    assert session.status.deferrals == 0


def test_files_without_a_database_explain_themselves_once(tmp_path, clock, wall, fake_ops):
    ops = fake_ops(None, original_path=str(tmp_path / "sample.exe"))
    session = make(ops, clock, wall)
    assert drive(session) == (Action.NONE, [])  # nothing to say while unmodified
    ops.status["modified"] = True
    action, events = drive(session)
    assert action is Action.NONE
    assert kinds(events) == ["no_database"] and events[0].level == "info"
    assert "Create Missing Databases" in events[0].message
    for _ in range(3):
        clock.advance(1000)
        assert drive(session) == (Action.NONE, [])
    # Once saved (a database exists), autosave works.
    database = tmp_path / "sample.exe.bndb"
    database.write_bytes(b"db")
    ops.status["database_path"] = str(database)
    session.poll()
    clock.advance(300)
    assert drive(session)[0] is Action.SAVE


def test_manual_save_without_a_database(tmp_path, clock, wall, fake_ops):
    ops = fake_ops(None, original_path=str(tmp_path / "sample.exe"))
    session = make(ops, clock, wall, automatic=False)
    assert not session.finished  # not served yet
    session.request_save()
    action, events = session.poll()
    assert action is Action.NONE
    assert kinds(events) == ["manual_refused"] and events[0].level == "warn"
    assert session.finished
    session.request_save()
    assert not session.finished


def test_missing_database_is_created_next_to_the_file(tmp_path, clock, wall, fake_ops):
    binary = tmp_path / "sample.exe"
    binary.write_bytes(b"MZ")
    ops = fake_ops(None, original_path=str(binary), name="sample.exe")
    session = make(ops, clock, wall, create_database=True)
    ops.status["modified"] = True
    session.poll()
    clock.advance(300)
    action, events = drive(session)
    created = str(binary) + ".bndb"
    assert action is Action.SAVE
    assert ops.saves == [("create", created)]
    assert kinds(events) == ["created", "backed_up"]
    assert events[0].message == f"Autosave created the database {created} for sample.exe."
    assert os.path.isfile(created)
    assert session.status.database_path == created
    assert len(backup_names(created)) == 1


def test_existing_files_are_never_overwritten(tmp_path, clock, wall, fake_ops):
    binary = tmp_path / "sample.exe"
    existing = tmp_path / "sample.exe.bndb"
    existing.write_bytes(b"someone else's database")
    ops = fake_ops(None, original_path=str(binary), name="sample.exe")
    session = make(ops, clock, wall, create_database=True)
    ops.status["modified"] = True
    action, events = drive(session)
    assert action is Action.NONE
    assert kinds(events) == ["database_exists"] and events[0].level == "warn"
    assert str(existing) in events[0].message
    clock.advance(10_000)
    assert drive(session) == (Action.NONE, [])
    assert ops.saves == [] and existing.read_bytes() == b"someone else's database"


def test_files_that_must_not_get_a_database(tmp_path, clock, wall, fake_ops):
    ops = fake_ops(None, original_path=str(tmp_path / "sample.exe"))
    ops.status.update(modified=True, can_create_database=False)
    session = make(ops, clock, wall, create_database=True)
    assert kinds(drive(session)[1]) == ["cannot_create"]
    other = fake_ops(None, original_path=None)
    other.status["modified"] = True
    assert kinds(drive(make(other, clock, wall, create_database=True))[1]) == ["cannot_create"]


def test_probe_failures_end_the_session(database, clock, wall, fake_ops):
    ops = fake_ops(str(database))
    session = make(ops, clock, wall)
    ops.probe_error = RuntimeError("view is gone")
    for _ in range(PROBE_FAILURE_LIMIT - 1):
        assert session.poll() == (Action.NONE, [])
    ops.probe_error = None
    session.poll()  # a good probe resets the count
    ops.probe_error = RuntimeError("view is gone")
    for _ in range(PROBE_FAILURE_LIMIT - 1):
        assert session.poll() == (Action.NONE, [])
    action, events = session.poll()
    assert kinds(events) == ["probe_failed"] and events[0].level == "error"
    assert "view is gone" in events[0].message
    assert session.finished and session.closed
    assert session.poll() == (Action.NONE, [])


def test_probe_must_return_a_view_status(database, clock, wall, fake_ops):
    ops = fake_ops(str(database))
    ops.probe_result = {"modified": True}
    session = make(ops, clock, wall)
    events = []
    for _ in range(PROBE_FAILURE_LIMIT):
        events += session.poll()[1]
    assert kinds(events) == ["probe_failed"]
    assert "did not return a ViewStatus" in events[0].message


def test_closed_views_end_the_session(database, clock, wall, fake_ops):
    ops = fake_ops(str(database))
    session = make(ops, clock, wall)
    ops.status.update(closed=True, modified=True)
    action, events = session.poll()
    assert action is Action.NONE and kinds(events) == ["closed"] and events[0].level == "debug"
    assert session.finished and session.status.finished
    clock.advance(10_000)
    assert session.poll() == (Action.NONE, [])


@pytest.mark.parametrize(
    "result, detail",
    [
        (SaveResult.FAILED, ""),
        (False, ""),
        ("unexpected", ""),
        (OSError(5, "Input/output error"), ": Input/output error"),
        (RuntimeError("main thread did not run the save"), ": main thread did not run the save"),
    ],
)
def test_failed_saves_are_reported_and_retried(database, clock, wall, fake_ops, result, detail):
    ops = fake_ops(str(database))
    ops.save_results = [result]
    session = make(ops, clock, wall, interval=60)
    ops.status["modified"] = True
    session.poll()
    clock.advance(60)
    action, events = drive(session)
    assert action is Action.SAVE
    assert events == [
        SessionEvent("error", "save_failed", f"Autosave could not save sample.exe.bndb{detail}. Retrying in 30 s.")
    ]
    assert session.status.last_error == f"Saving failed{detail}"
    assert session.status.save_failures == 1 and session.status.state == "waiting"
    clock.advance(30)
    action, events = drive(session)
    assert action is Action.SAVE and kinds(events) == ["saved", "backed_up"]
    assert session.status.last_error is None


def test_save_returning_true_counts_as_saved(database, clock, wall, fake_ops):
    ops = fake_ops(str(database))
    ops.save_results = [True]
    session = make(ops, clock, wall, interval=60)
    ops.status["modified"] = True
    session.poll()
    clock.advance(60)
    assert kinds(drive(session)[1]) == ["saved", "backed_up"]


def test_skipped_saves_are_retried(database, clock, wall, fake_ops):
    ops = fake_ops(str(database))
    ops.save_results = [SaveResult.SKIPPED]
    session = make(ops, clock, wall, interval=60)
    ops.status["modified"] = True
    session.poll()
    clock.advance(60)
    action, events = drive(session)
    assert kinds(events) == ["skipped"] and events[0].level == "debug"
    assert session.status.state == "waiting" and session.status.save_failures == 0
    clock.advance(15)
    assert drive(session)[0] is Action.SAVE
    assert session.status.saves == 1


def test_skipped_manual_saves_are_requested_again(database, clock, wall, fake_ops):
    ops = fake_ops(str(database))
    ops.save_results = [SaveResult.SKIPPED]
    session = make(ops, clock, wall)
    session.request_save()
    assert drive(session)[0] is Action.SAVE
    action, events = drive(session)  # no waiting: the request was renewed
    assert action is Action.SAVE and kinds(events) == ["saved", "backed_up"]


def test_suspension_and_the_guard(database, clock, wall, fake_ops):
    ops = fake_ops(str(database))
    session = make(ops, clock, wall, interval=60)
    ops.status["modified"] = True
    session.poll()
    clock.advance(60)
    action, _ = session.poll()
    assert action is Action.SAVE
    session.suspend(CLOSING, clock.now)  # the UI started closing the file
    assert session.suspension == (CLOSING, clock.now) and not session.may_save()
    events = session.perform(action)
    assert ops.guard_results == [False] and kinds(events) == ["skipped"]
    ops.probe_error = AssertionError("suspended sessions must not probe")
    clock.advance(1000)
    assert session.poll() == (Action.NONE, [])
    assert session.status.suspended == CLOSING
    session.request_save()
    assert session.poll() == (Action.NONE, [])  # still suspended
    session.resume()
    ops.probe_error = None
    assert session.may_save() and session.suspension is None
    assert drive(session)[0] is Action.SAVE


def test_stop(database, clock, wall, fake_ops):
    ops = fake_ops(str(database))
    session = make(ops, clock, wall)
    session.stop()
    assert session.stopped and session.finished and not session.may_save()
    ops.status["modified"] = True
    clock.advance(10_000)
    assert session.poll() == (Action.NONE, [])


def test_backup_failures_do_not_stop_autosaving(database, tmp_path, clock, wall, fake_ops):
    blocker = tmp_path / "blocker"
    blocker.write_bytes(b"x")
    ops = fake_ops(str(database))
    session = make(ops, clock, wall, interval=60, backup_directory=str(blocker / "sub"))
    ops.status["modified"] = True
    session.poll()
    clock.advance(60)
    action, events = drive(session)
    assert kinds(events) == ["saved", "backup_failed"] and events[1].level == "error"
    assert session.status.backup_failures == 1 and session.status.state == "idle"
    assert session.status.last_error.startswith("Backup failed: ")
    ops.status["modified"] = True
    session.poll()
    clock.advance(60)
    assert kinds(drive(session)[1]) == ["saved", "backup_failed"]
    assert session.status.saves == 2


def test_missing_database_file_at_backup_time(tmp_path, clock, wall, fake_ops):
    ops = fake_ops(str(tmp_path / "gone.bndb"))
    ops.content = b""
    ops.on_save = lambda fake: None
    ops.save_results = [SaveResult.SAVED]
    session = make(ops, clock, wall)
    session.request_save()
    events = drive(session)[1]
    assert kinds(events) == ["saved", "backup_failed"]
    assert "cannot read" in events[1].message


def test_unexpected_backup_errors_are_contained(database, clock, wall, fake_ops, monkeypatch):
    def explode(*args, **kwargs):
        raise LookupError("boom")

    monkeypatch.setattr(session_module, "rotate_backup", explode)
    ops = fake_ops(str(database))
    session = make(ops, clock, wall)
    session.request_save()
    events = drive(session)[1]
    assert events[-1] == SessionEvent(
        "error", "backup_failed", "Autosave could not back up sample.exe.bndb: unexpected LookupError: boom."
    )
    assert session.status.state == "idle"


def test_incomplete_copies_are_deleted(database, clock, wall, fake_ops, monkeypatch):
    real_rotate = session_module.rotate_backup

    def tearing_rotate(*args, **kwargs):
        path = real_rotate(*args, **kwargs)
        with open(path, "r+b") as handle:  # lose the last page, as a torn copy would
            handle.truncate(os.path.getsize(path) - 4096)
        return path

    ops = fake_ops(str(database))
    ops.content = b"y" * 10_000
    monkeypatch.setattr(session_module, "rotate_backup", tearing_rotate)
    session = make(ops, clock, wall)
    session.request_save()
    events = drive(session)[1]
    assert kinds(events) == ["saved", "backup_failed"]
    assert "the copy was not a complete database" in events[1].message and "and was deleted" in events[1].message
    assert backup_names(database) == [] and session.status.last_backup is None
    monkeypatch.undo()
    session.request_save()
    assert kinds(drive(session)[1]) == ["saved", "backed_up"]  # the next copy is fine


def test_removing_a_missing_copy_is_harmless(tmp_path):
    name = NamingTemplate(DEFAULT_NAMING).render_millis("sample.exe", ".bndb", 1_234_567_890_123)
    discard_backup(str(tmp_path / name), str(tmp_path), "sample.exe.bndb")


def test_only_a_backup_of_the_database_is_discarded(tmp_path):
    """discard_backup deletes nothing but a backup name of that database in that folder."""
    other = tmp_path / "notes.bndb"
    other.write_bytes(b"x")
    discard_backup(str(other), str(tmp_path), "sample.exe.bndb")
    assert other.exists()
    name = NamingTemplate(DEFAULT_NAMING).render_millis("sample.exe", ".bndb", 1_234_567_890_123)
    (tmp_path / "elsewhere").mkdir()
    outside = tmp_path / "elsewhere" / name
    outside.write_bytes(b"x")
    discard_backup(str(outside), str(tmp_path), "sample.exe.bndb")
    assert outside.exists()
    inside = tmp_path / name
    inside.write_bytes(b"x")
    discard_backup(str(inside), str(tmp_path), "sample.exe.bndb")
    assert not inside.exists()


def test_files_that_are_not_sqlite_are_copied_unchecked(database, clock, wall, fake_ops):
    database.write_bytes(b"not an SQLite file at all")
    ops = fake_ops(str(database))
    ops.save_results = [SaveResult.SAVED]  # leaves the file as it is
    session = make(ops, clock, wall)
    session.request_save()
    assert kinds(drive(session)[1]) == ["saved", "backed_up"]
    assert len(backup_names(database)) == 1


def test_databases_over_the_size_limit_are_not_copied(database, clock, wall, fake_ops):
    ops = fake_ops(str(database))
    ops.content = b"x" * (2 * MIB)
    session = make(ops, clock, wall, max_backup_mib=1)
    session.request_save()
    events = drive(session)[1]
    assert kinds(events) == ["saved", "too_large"] and events[1].level == "warn"
    assert "2.0 MiB" in events[1].message and "1.0 MiB" in events[1].message
    session.request_save()
    assert kinds(drive(session)[1]) == ["saved"]  # said once
    assert backup_names(database) == []
    ops.content = b"small"
    session.request_save()
    assert kinds(drive(session)[1]) == ["saved", "backed_up"]
    ops.content = b"x" * (2 * MIB)
    session.request_save()
    assert kinds(drive(session)[1]) == ["saved", "too_large"]  # reported again after a good backup


def test_backups_can_be_turned_off(database, clock, wall, fake_ops):
    ops = fake_ops(str(database))
    session = make(ops, clock, wall, backups_enabled=False)
    session.request_save()
    assert kinds(drive(session)[1]) == ["saved"]
    assert backup_names(database) == []


def test_backup_step_with_backups_turned_off_in_between(database, clock, wall, fake_ops):
    ops = fake_ops(str(database))
    session = make(ops, clock, wall)
    scheduler = session.scheduler
    scheduler.request_save()
    scheduler.tick(clock.now, False, False)
    assert scheduler.save_finished(clock.now, True) is Action.BACKUP
    session.update_config(AutosaveConfig(backups_enabled=False))
    assert session.perform(Action.BACKUP) == []
    assert scheduler.state is State.IDLE and backup_names(database) == []


def test_old_backups_are_pruned(database, clock, wall, fake_ops):
    ops = fake_ops(str(database))
    session = make(ops, clock, wall, max_backups=2)
    for _ in range(4):
        wall.advance(60)
        session.request_save()
        events = drive(session)[1]
    assert len(backup_names(database)) == 2
    assert events[-1] == SessionEvent("debug", "pruned", "Autosave removed 1 old backup of sample.exe.bndb.")


def test_prune_failures_are_reported(database, clock, wall, fake_ops, monkeypatch):
    failures = tuple((f"/b/{index}", "Permission denied") for index in range(8))
    monkeypatch.setattr(
        session_module, "prune_backups", lambda *args, **kwargs: PruneResult(deleted=("/b/x", "/b/y"), failed=failures, kept=())
    )
    ops = fake_ops(str(database))
    session = make(ops, clock, wall)
    session.request_save()
    events = drive(session)[1]
    assert kinds(events) == ["saved", "backed_up", "pruned"] + ["prune_failed"] * 5
    assert events[2].message == "Autosave removed 2 old backups of sample.exe.bndb."
    assert events[3].message == "Autosave could not remove the old backup /b/0: Permission denied."


def test_a_prune_error_does_not_undo_a_finished_backup(database, clock, wall, fake_ops, monkeypatch):
    """The copy is complete before pruning starts, so a folder that cannot be listed is only a warning."""

    def unlistable(*args, **kwargs):
        raise RotationError("cannot list the backup folder: Permission denied")

    monkeypatch.setattr(session_module, "prune_backups", unlistable)
    ops = fake_ops(str(database))
    session = make(ops, clock, wall)
    session.request_save()
    events = drive(session)[1]
    assert kinds(events) == ["saved", "backed_up", "prune_failed"]
    assert events[2] == SessionEvent(
        "warn",
        "prune_failed",
        "Autosave could not remove old backups of sample.exe.bndb: cannot list the backup folder: Permission denied.",
    )
    status = session.status
    assert status.backups == 1 and status.backup_failures == 0 and status.last_error is None
    assert session.scheduler.backups == 1 and session.scheduler.backup_failures == 0
    assert len(backup_names(database)) == 1 and status.last_backup is not None
    assert session.scheduler.state is State.IDLE


def test_update_config(database, clock, wall, fake_ops, tmp_path):
    ops = fake_ops(None, original_path=str(tmp_path / "sample.exe"))
    session = make(ops, clock, wall)
    ops.status["modified"] = True
    assert kinds(drive(session)[1]) == ["no_database"]
    assert drive(session)[1] == []
    same = session.config
    session.update_config(same)  # no change, nothing happens
    assert drive(session)[1] == []
    session.update_config(AutosaveConfig(interval=60))
    assert session.config.interval == 60
    assert kinds(drive(session)[1]) == ["no_database"]  # notices start over after a change
    with pytest.raises(TypeError):
        session.update_config({"interval": 5})  # type: ignore[arg-type]
    other = make(fake_ops(str(database)), clock, wall)
    other._ops.status["modified"] = True
    other.poll()
    assert other.status.seconds_until_save == 300.0
    other.update_config(AutosaveConfig(interval=60))
    assert other.status.seconds_until_save == 60.0


def test_names_follow_the_view(database, clock, wall, fake_ops):
    ops = fake_ops(str(database), name="renamed.bndb")
    session = make(ops, clock, wall)
    session.poll()
    assert session.name == "renamed.bndb" == session.status.name
    ops.status["name"] = ""
    session.poll()
    assert session.name == "renamed.bndb"


def test_one_off_sessions(database, clock, wall, fake_ops):
    ops = fake_ops(str(database))
    session = make(ops, clock, wall, automatic=False)
    ops.status["modified"] = True
    clock.advance(10_000)
    assert drive(session) == (Action.NONE, [])  # never saves on its own
    session.request_save()
    assert not session.finished
    assert kinds(drive(session)[1]) == ["saved", "backed_up"]
    assert session.finished
    session.automatic = True
    assert session.automatic and not session.finished


def test_perform_checks_the_state(database, clock, wall, fake_ops):
    session = make(fake_ops(str(database)), clock, wall)
    assert session.perform(Action.NONE) == []
    with pytest.raises(SchedulerError):
        session.perform(Action.SAVE)
    with pytest.raises(SchedulerError):
        session.perform(Action.BACKUP)


def test_interrupted_saves_do_not_leave_the_machine_stuck(database, clock, wall, fake_ops):
    ops = fake_ops(str(database))
    ops.save_results = [KeyboardInterrupt()]
    session = make(ops, clock, wall)
    session.request_save()
    action, _ = session.poll()
    with pytest.raises(KeyboardInterrupt):
        session.perform(action)
    assert session.scheduler.state is State.WAITING
    assert session.status.save_failures == 1


def test_abandon_if_stuck_during_a_backup(database, clock, wall, fake_ops):
    session = make(fake_ops(str(database)), clock, wall)
    session.abandon_if_stuck()  # nothing to do
    scheduler = session.scheduler
    scheduler.request_save()
    scheduler.tick(clock.now, False, False)
    scheduler.save_finished(clock.now, True)
    session.abandon_if_stuck()
    assert scheduler.state is State.IDLE and session.status.backup_failures == 1


def test_a_backup_without_a_database_path_fails_cleanly(database, clock, wall, fake_ops):
    session = make(fake_ops(str(database)), clock, wall)
    scheduler = session.scheduler
    scheduler.request_save()
    scheduler.tick(clock.now, False, False)
    scheduler.save_finished(clock.now, True)
    events = session.perform(Action.BACKUP)  # no poll ever saw a database path
    assert kinds(events) == ["backup_failed"] and "database path is unknown" in events[0].message
    assert scheduler.state is State.IDLE


def test_status_survives_an_unusable_database_path(clock, wall, fake_ops):
    ops = fake_ops("   ")
    session = make(ops, clock, wall)
    session.poll()
    assert session.status.database_path == "   " and session.status.backup_directory is None


def test_a_save_without_a_target_fails_cleanly(database, clock, wall, fake_ops):
    ops = fake_ops(str(database))
    session = make(ops, clock, wall)
    session.request_save()
    action, _ = session.poll()
    session._target = None  # defensive path: nothing to save to
    events = session.perform(action)
    assert events[0].kind == "save_failed" and "nothing to save to" in events[0].message
    assert ops.saves == []


def test_constructor_validation(fake_ops):
    with pytest.raises(TypeError):
        AutosaveSession(fake_ops(None), {"interval": 300})  # type: ignore[arg-type]
    assert AutosaveSession(fake_ops(None), AutosaveConfig()).name == "untitled"


def test_describe_error():
    assert describe_error(OSError(2, "No such file or directory", "x.bndb")) == "No such file or directory: x.bndb"
    assert describe_error(OSError(13, "Permission denied")) == "Permission denied"
    assert describe_error(ValueError("")) == "ValueError"
    assert describe_error(RuntimeError("line one\n  line two")) == "line one line two"
    long = describe_error(RuntimeError("x" * 2000))
    assert len(long) == session_module.MAX_MESSAGE_LENGTH and long.endswith("...")


def test_reason_notices():
    kind, level, text = reason_notice("no_database", "a.exe")
    assert (kind, level) == ("no_database", "info") and text.startswith("a.exe has no database yet")
    kind, level, text = reason_notice("cannot_create", "a.exe")
    assert (kind, level) == ("cannot_create", "info") and "project" in text
    kind, level, text = reason_notice("database_exists", "a.exe", "/x/a.exe.bndb")
    assert (kind, level) == ("database_exists", "warn") and "/x/a.exe.bndb already exists" in text
    assert "the database file next to it" in reason_notice("database_exists", "a.exe")[2]


def test_view_status_defaults():
    status = ViewStatus()
    assert not status.closed and not status.modified and not status.busy
    assert status.database_path is None and status.original_path is None and status.can_create_database
