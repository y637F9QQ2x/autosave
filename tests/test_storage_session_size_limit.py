"""AutosaveSession: a size limit that removes backups the retention tiers wanted is
reported once (at warn level) and shown in the status."""

from __future__ import annotations

import dataclasses

import pytest

from autosave.core.config import AutosaveConfig
from autosave.core.retention import BackupInfo
from autosave.core.scheduler import Action
from autosave.storage import session as session_module
from autosave.storage.rotation import PruneResult, list_backups, prune_backups
from autosave.storage.session import AutosaveSession, SessionEvent

OLDEST = 1_800_000_000.0  # 2027-01-15T08:00:00Z


@pytest.fixture
def database(tmp_path, database_file):
    path = tmp_path / "sample.exe.bndb"
    path.write_bytes(database_file(b"initial"))
    return path


def make(ops, clock, wall, **config):
    config.setdefault("baseline_backup", False)
    return AutosaveSession(
        ops, AutosaveConfig(**config), name="sample.exe.bndb", automatic=True, clock=clock, wall_clock=wall
    )


def save(session, wall):
    wall.advance(60)
    session.request_save()
    action, events = session.poll()
    if action is not Action.NONE:
        events = events + session.perform(action)
    return events


def scripted(monkeypatch, results):
    """Make pruning return ``results`` one after the other."""
    queue = list(results)

    def fake_prune(*args, **kwargs):
        return queue.pop(0)

    monkeypatch.setattr(session_module, "prune_backups", fake_prune)


def result(dropped, kept=(BackupInfo("/b/old", 10, OLDEST),)):
    return PruneResult(deleted=("/b/x",) * dropped, failed=(), kept=tuple(kept), dropped_by_size=dropped)


def test_size_limited_history_is_reported_once_and_shown(database, clock, wall, fake_ops, monkeypatch):
    scripted(monkeypatch, [result(3), result(2), result(0), result(1, kept=())])
    session = make(fake_ops(str(database)), clock, wall)
    assert session.status.size_limited == 0
    events = save(session, wall)
    warnings = [event for event in events if event.kind == "size_limited"]
    assert warnings == [
        SessionEvent(
            "warn",
            "size_limited",
            "Autosave removed 3 backups of sample.exe.bndb that the retention settings would keep, to stay "
            "within the backup size limit (2048.0 MiB); the kept history reaches back only to "
            "2027-01-15 08:00:00 UTC.",
        )
    ]
    assert session.status.size_limited == 3
    # Still limited: no second warning, but the status follows the last pruning.
    events = save(session, wall)
    assert not [event for event in events if event.kind == "size_limited"]
    assert session.status.size_limited == 2
    # Back within the limit: the status clears and a later shortening warns again.
    events = save(session, wall)
    assert not [event for event in events if event.kind == "size_limited"] and session.status.size_limited == 0
    events = save(session, wall)
    assert [event.message for event in events if event.kind == "size_limited"] == [
        "Autosave removed 1 backup of sample.exe.bndb that the retention settings would keep, to stay "
        "within the backup size limit (2048.0 MiB)."
    ]
    assert session.status.size_limited == 1


def test_no_limit_text_without_a_size_limit(database, clock, wall, fake_ops, monkeypatch):
    scripted(monkeypatch, [result(2)])
    session = make(fake_ops(str(database)), clock, wall, max_backup_mib=0)
    events = save(session, wall)
    (warning,) = [event for event in events if event.kind == "size_limited"]
    assert "within the backup size limit;" in warning.message


def test_a_failed_prune_leaves_the_size_status_alone(database, clock, wall, fake_ops, monkeypatch):
    calls = {"count": 0}

    def flaky(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            return result(4)
        raise OSError("folder gone")

    monkeypatch.setattr(session_module, "prune_backups", flaky)
    session = make(fake_ops(str(database)), clock, wall)
    save(session, wall)
    events = save(session, wall)
    assert "prune_failed" in [event.kind for event in events]
    assert session.status.size_limited == 4


def test_real_pruning_reports_the_size_limit(database, clock, wall, fake_ops, monkeypatch):
    """End to end with the real retention plan: a limit only the newest backup fits in."""
    session = make(fake_ops(str(database)), clock, wall, max_backup_mib=1)
    size = database.stat().st_size

    def tiny_limit(directory, name, naming, policy, **kwargs):
        return prune_backups(directory, name, naming, dataclasses.replace(policy, max_total_bytes=size + size // 2), **kwargs)

    monkeypatch.setattr(session_module, "prune_backups", tiny_limit)
    save(session, wall)
    assert session.status.size_limited == 0
    events = save(session, wall)
    assert [event.kind for event in events].count("size_limited") == 1
    assert session.status.size_limited == 1
    location = session.location()
    assert len(list_backups(location.directory, location.name, session_module.AutosaveConfig().naming)) == 1
    assert session.status_with_inventory().size_limited == 1


def test_the_reach_ignores_the_old_as_opened_backup(database, clock, wall, fake_ops, monkeypatch):
    """The protected as-opened backup is days older than the history the limit shortened."""
    baseline = BackupInfo("/b/opened", 10, OLDEST - 5 * 86400)
    kept = (BackupInfo("/b/new", 10, OLDEST + 120), BackupInfo("/b/mid", 10, OLDEST + 60), BackupInfo("/b/old", 10, OLDEST))
    scripted(monkeypatch, [result(2, kept=kept + (baseline,)), result(0), result(1, kept=(baseline,))])
    session = AutosaveSession(
        fake_ops(str(database)),
        AutosaveConfig(baseline_backup=False),
        name="sample.exe.bndb",
        automatic=True,
        clock=clock,
        wall_clock=wall,
        baseline="/b/opened",
    )
    events = save(session, wall)
    assert [event.message for event in events if event.kind == "size_limited"] == [
        "Autosave removed 2 backups of sample.exe.bndb that the retention settings would keep, to stay "
        "within the backup size limit (2048.0 MiB); apart from the as-opened backup, the kept history "
        "reaches back only to 2027-01-15 08:00:00 UTC."
    ]
    save(session, wall)
    events = save(session, wall)
    # Only the as-opened backup is left: no history reach to report.
    assert [event.message for event in events if event.kind == "size_limited"] == [
        "Autosave removed 1 backup of sample.exe.bndb that the retention settings would keep, to stay "
        "within the backup size limit (2048.0 MiB)."
    ]


def test_failed_deletes_are_not_reported_as_size_limited(database, clock, wall, fake_ops, monkeypatch):
    """End to end: when the size limit's deletions fail, nothing was removed, so no warning."""
    session = make(fake_ops(str(database)), clock, wall, max_backup_mib=1)
    size = database.stat().st_size

    def tiny_limit(directory, name, naming, policy, **kwargs):
        return prune_backups(directory, name, naming, dataclasses.replace(policy, max_total_bytes=size + size // 2), **kwargs)

    def refuse(path):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(session_module, "prune_backups", tiny_limit)
    save(session, wall)
    monkeypatch.setattr(session_module.os, "remove", refuse)
    events = save(session, wall)
    kinds = [event.kind for event in events]
    assert "prune_failed" in kinds and "size_limited" not in kinds
    assert session.status.size_limited == 0
