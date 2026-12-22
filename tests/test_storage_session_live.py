"""Sessions and the service with a live database: a database another connection keeps
locked, and the descriptors kept where file locks belong to the process."""

from __future__ import annotations

import os
import sqlite3
import time

import pytest

from autosave.storage import live_file, sqlite_backup
from autosave.core.config import AutosaveConfig
from autosave.core.layout import default_backup_dir
from autosave.core.scheduler import Action
from autosave.storage.service import AutosaveService
from autosave.storage.session import PROBE_FAILURE_LIMIT, AutosaveSession


@pytest.fixture
def database(tmp_path, database_file):
    path = tmp_path / "sample.exe.bndb"
    path.write_bytes(database_file(b"as opened"))
    old = time.time() - 3600
    os.utime(path, (old, old))
    return path


def make(ops, clock, wall, **config):
    config.setdefault("baseline_backup", False)
    return AutosaveSession(ops, AutosaveConfig(**config), name="sample.exe.bndb", clock=clock, wall_clock=wall)


def drive(session):
    action, events = session.poll()
    if action is not Action.NONE:
        events = events + session.perform(action)
    return action, events


def backups(database):
    folder = default_backup_dir(str(database))
    return sorted(os.listdir(folder)) if os.path.isdir(folder) else []


class LockingOps:
    """Saves like Binary Ninja would, then another connection keeps the database locked."""

    def __init__(self, ops, database):
        self.ops = ops
        self.database = database
        self.holder = None

    def lock(self, ops):
        self.holder = sqlite3.connect(str(self.database), isolation_level=None)
        self.holder.execute("BEGIN EXCLUSIVE")

    def unlock(self):
        self.holder.rollback()
        self.holder.close()
        self.holder = None


def test_a_database_locked_for_too_long_fails_the_backup_and_the_next_one_works(
    database, clock, wall, fake_ops, monkeypatch
):
    monkeypatch.setattr(sqlite_backup, "LOCK_TIMEOUT", 0.3)
    monkeypatch.setattr(sqlite_backup, "BUSY_TIMEOUT", 0.1)
    ops = fake_ops(str(database))
    locking = LockingOps(ops, database)
    ops.on_save = locking.lock  # the lock is taken right after the save, before the backup
    session = make(ops, clock, wall)
    session.request_save()
    started = time.monotonic()
    try:
        _, events = drive(session)
    finally:
        locking.unlock()
    if os.environ.get("AUTOSAVE_PERF"):  # clock budgets are opt-in: shared CI runners are slower
        assert time.monotonic() - started < 8  # the worker is free again: other files get their turn
    assert "backup_failed" in [event.kind for event in events]
    status = session.status
    assert status.backup_state == "failed" and "stayed locked by another connection" in status.backup_note
    assert status.backup_failures == 1 and backups(database) == []
    ops.on_save = None
    clock.advance(1)
    session.request_save()
    _, events = drive(session)
    assert "backed_up" in [event.kind for event in events]
    assert session.status.backup_state is None and len(backups(database)) == 1


def process_locks(monkeypatch):
    monkeypatch.setattr(live_file, "PROCESS_WIDE_LOCKS", True)


def test_sessions_keep_one_descriptor_and_close_it_when_stopped(database, clock, wall, fake_ops, monkeypatch):
    process_locks(monkeypatch)
    session = make(fake_ops(str(database)), clock, wall)
    assert session._live.process_locks
    session.request_save()
    drive(session)
    assert len(backups(database)) == 1
    assert session._live.kept == 1  # the copy, both checks: one descriptor, still open
    clock.advance(1)
    session.request_save()
    drive(session)
    assert len(backups(database)) == 2 and session._live.kept == 1
    session.stop()
    assert session._live.kept == 0 and session._live.closed
    os.remove(database)  # nothing keeps it open any more (Windows refuses to delete open files)


def test_closed_files_release_their_descriptors(database, clock, wall, fake_ops, monkeypatch):
    process_locks(monkeypatch)
    ops = fake_ops(str(database))
    session = make(ops, clock, wall)
    session.request_save()
    drive(session)
    assert session._live.kept == 1
    ops.status["closed"] = True
    session.poll()
    assert session.closed and session._live.kept == 0


def test_views_that_cannot_be_read_release_their_descriptors(database, clock, wall, fake_ops, monkeypatch):
    process_locks(monkeypatch)
    ops = fake_ops(str(database))
    session = make(ops, clock, wall)
    session.request_save()
    drive(session)
    ops.probe_error = RuntimeError("view is gone")
    for _ in range(PROBE_FAILURE_LIMIT):
        session.poll()
    assert session.closed and session._live.kept == 0


def test_stopping_during_a_backup_closes_the_descriptor_afterwards(database, clock, wall, fake_ops, monkeypatch):
    process_locks(monkeypatch)
    ops = fake_ops(str(database))
    session = make(ops, clock, wall)
    seen = []

    def verify(source, copy, thorough, live, cancelled):
        session.stop()  # the user disables autosave while the copy is checked
        seen.append(live.kept)
        return None

    monkeypatch.setattr("autosave.storage.session.verify_backup", verify)
    session.request_save()
    drive(session)
    assert seen == [1] and session._live.kept == 0


def make_service(clock, wall):
    def runner(task, label):
        task()

    return AutosaveService(
        runner=runner, clock=clock, wall_clock=wall, threaded=False, config=AutosaveConfig(baseline_backup=False)
    )


def spy_release(monkeypatch):
    released = []
    real = AutosaveSession.release_files

    def release(self):
        released.append(self)
        real(self)

    monkeypatch.setattr(AutosaveSession, "release_files", release)
    return released


def test_the_service_releases_sessions_it_drops(database, clock, wall, fake_ops, monkeypatch):
    released = spy_release(monkeypatch)
    service = make_service(clock, wall)
    ops = fake_ops(str(database))
    service.request_save("a", ops, name="sample.exe.bndb")  # a one-off session for a manual save
    (session,) = service._sessions.values()
    service.run_once()
    assert "a" not in service._sessions and released == [session]  # finished, dropped and released
    service.add("b", fake_ops(str(database)))
    (other,) = service._sessions.values()
    service.remove("b")
    assert released[-1] is other
    service.add("c", fake_ops(str(database)))
    service.forget("c")
    service.add("d", fake_ops(str(database)))
    service.clear()
    assert len(released) == 4
    service.request_save("e", ops)
    (one_off,) = service._sessions.values()
    one_off._closed = True  # finished, but not swept yet
    service.request_save("e", ops)
    assert released[-1] is one_off and service._sessions["e"] is not one_off


def test_a_finished_session_that_is_replaced_is_released(database, clock, wall, fake_ops, monkeypatch):
    released = spy_release(monkeypatch)
    service = make_service(clock, wall)
    ops = fake_ops(str(database))
    service.add("a", ops)
    (old,) = service._sessions.values()
    old._closed = True  # finished, but not swept yet
    assert service.add("a", ops) is True
    assert released == [old] and service._sessions["a"] is not old
