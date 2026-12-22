"""Tiered retention, its settings, project backup folders and backup requests."""

from __future__ import annotations

import os

import pytest

from autosave.core import retention
from autosave.core.config import AutosaveConfig, coerce_config
from autosave.core.layout import (
    PROJECT_BACKUP_SUFFIX,
    ProjectLocation,
    backup_dir_for,
    backup_file_name,
    path_key,
    safe_component,
)
from autosave.core.retention import BackupInfo, RetentionPolicy
from autosave.core.scheduler import Action, AutosaveScheduler, SchedulerConfig, State

HOUR = 3600
DAY = 86400
BASE = 1_800_000_000.0  # 2027-01-15T08:00:00Z


def at(*offsets: float) -> list[BackupInfo]:
    """Backups taken ``offset`` seconds before BASE (b0 is the newest)."""
    return [BackupInfo(f"/b/b{index}", 1, BASE - offset) for index, offset in enumerate(offsets)]


def kept(plan) -> list[str]:
    return [backup.path for backup in plan.keep]


# --------------------------------------------------------------- retention


def test_hourly_tier_keeps_the_newest_backup_of_each_hour():
    # Every 20 minutes for 6 hours: 18 backups.
    items = at(*[minute * 60 for minute in range(0, 360, 20)])
    plan = RetentionPolicy(max_count=2, max_total_bytes=None, keep_hourly=4).plan(items)
    # b0, b1 (newest two) + the newest of each of the 4 hours counted back from b0.
    hours = {int((BASE - minute * 60) // HOUR) for minute in range(0, 360, 20)}
    newest_hour = int(BASE // HOUR)
    expected = {"/b/b0", "/b/b1"}
    for hour in sorted(hours, reverse=True):
        if newest_hour - hour >= 4:
            break
        first = next(b for b in items if int(b.timestamp // HOUR) == hour)
        expected.add(first.path)
    assert set(kept(plan)) == expected and len(expected) == 4  # b0 and b1 are also hourly representatives
    deleted = [backup.path for backup in plan.delete]
    assert deleted == sorted(deleted, key=lambda path: BASE - int(path[4:]))  # oldest first
    assert set(deleted) | set(kept(plan)) == {b.path for b in items}


def test_daily_tier_uses_local_days():
    # 05:13 and 11:30 UTC are the same UTC day but different days at UTC-8 (midnight = 08:00 UTC).
    late = BackupInfo("/b/late", 1, 1_800_012_600.0)  # 2027-01-15T11:30Z
    items = [BackupInfo("/b/new", 1, 1_800_100_000.0), late, BackupInfo("/b/older", 1, 1_799_990_000.0)]
    utc = RetentionPolicy(max_count=1, max_total_bytes=None, keep_daily=3).plan(items)
    assert set(kept(utc)) == {"/b/new", "/b/late"}  # /b/older is on the same UTC day as /b/late
    shifted = RetentionPolicy(max_count=1, max_total_bytes=None, keep_daily=3, day_offset=-8 * HOUR).plan(items)
    assert set(kept(shifted)) == {"/b/new", "/b/late", "/b/older"}  # different local days


def test_tiers_are_measured_from_the_newest_backup():
    """A database left alone for a month keeps its history."""
    items = [BackupInfo(f"/b/d{day}", 1, BASE - 40 * DAY - day * DAY) for day in range(10)]
    plan = RetentionPolicy(max_count=1, max_total_bytes=None, keep_daily=7).plan(items)
    assert kept(plan) == [f"/b/d{day}" for day in range(7)]


def test_a_backup_named_far_ahead_does_not_anchor_the_tiers():
    """One backup made while the clock was years ahead must not thin away the real history."""
    hourly = [BackupInfo(f"/b/h{hour}", 1, BASE - hour * HOUR) for hour in range(72)]  # three days, BASE is 08:00Z
    future = BackupInfo("/b/future", 1, BASE + 4 * 365 * DAY)
    policy = RetentionPolicy(max_count=2, max_total_bytes=None, keep_hourly=24, keep_daily=7)
    plan = policy.plan(hourly + [future], now=BASE)
    # Measured back from at most an hour after now: the hours from now back (23 of
    # them, plus the hour of tolerance) and the newest backup of each of the days.
    # The far-ahead backup ranks after the real history, so the two max_count
    # slots go to h0 and h1 and no tier wants it.
    expected = {f"/b/h{hour}" for hour in range(23)} | {"/b/h33", "/b/h57"}
    assert set(kept(plan)) == expected
    assert {b.path for b in plan.delete} == {b.path for b in hourly} - expected | {"/b/future"}
    assert policy.apply(hourly + [future], now=BASE) == [b.path for b in plan.delete]
    # Without the current time the policy is unchanged: everything is measured from the newest name.
    assert set(kept(policy.plan(hourly + [future]))) == {"/b/future", "/b/h0"}
    # A newest backup within the tolerance still anchors the tiers as before.
    near = BackupInfo("/b/near", 1, BASE + 1800)
    assert policy.plan(hourly + [near], now=BASE) == policy.plan(hourly + [near])


def test_many_far_ahead_backups_do_not_take_the_count_tiers_or_size_budget():
    """Backups named in many future hours and days must not crowd out the real recent history."""
    hourly = [BackupInfo(f"/b/h{hour}", 10, BASE - hour * HOUR) for hour in range(48)]
    future = [BackupInfo(f"/b/f{index}", 10, BASE + 30 * DAY + index * 7 * HOUR) for index in range(200)]
    policy = RetentionPolicy(max_count=3, max_total_bytes=300, keep_hourly=24, keep_daily=7)
    plan = policy.plan(future + hourly, now=BASE)
    real = {f"/b/h{hour}" for hour in range(23)}  # the hours from now back within keep_hourly
    assert real <= set(kept(plan))
    assert not {b.path for b in future} & set(kept(plan))
    assert plan.kept_bytes <= 300
    # keep stays newest first and delete oldest first, as without the current time.
    assert [b.timestamp for b in plan.keep] == sorted((b.timestamp for b in plan.keep), reverse=True)
    assert [b.timestamp for b in plan.delete] == sorted(b.timestamp for b in plan.delete)
    assert {b.path for b in plan.keep} | {b.path for b in plan.delete} == {b.path for b in future + hourly}
    # Only max_count: the real newest backups get the slots, the future ones are left over.
    count_only = RetentionPolicy(max_count=3, max_total_bytes=None).plan(future + hourly, now=BASE)
    assert kept(count_only) == ["/b/h0", "/b/h1", "/b/h2"]
    # With spare slots the future backups are kept after the real ones.
    spare = RetentionPolicy(max_count=50, max_total_bytes=None).plan(hourly + future[:2], now=BASE)
    assert set(kept(spare)) == {b.path for b in hourly} | {"/b/f0", "/b/f1"}
    # Protected future backups are still never deleted.
    protected = policy.plan(future + hourly, protect=["/b/f199"], now=BASE)
    assert "/b/f199" in kept(protected) and real <= set(kept(protected))


@pytest.mark.parametrize("now, error", [("now", TypeError), (True, TypeError), (float("nan"), ValueError),
                                         (float("inf"), ValueError), (10**400, ValueError)])
def test_the_current_time_must_be_a_finite_number(now, error):
    with pytest.raises(error):
        RetentionPolicy().plan(at(0), now=now)


def test_size_limit_applies_to_the_wanted_backups_without_gaps():
    items = [BackupInfo(f"/b/h{hour}", 4, BASE - hour * HOUR) for hour in range(6)]
    plan = RetentionPolicy(max_count=1, max_total_bytes=10, keep_hourly=6).plan(items)
    assert kept(plan) == ["/b/h0", "/b/h1"]  # the third (12 bytes) does not fit: it and all older go
    assert [b.path for b in plan.delete] == [f"/b/h{hour}" for hour in (5, 4, 3, 2)]


def test_protected_backups_with_tiers():
    items = at(0, 60, 2 * HOUR, 5 * DAY)
    plan = RetentionPolicy(max_count=1, max_total_bytes=None, keep_hourly=1).plan(items, protect=["/b/b3"])
    assert set(kept(plan)) == {"/b/b0", "/b/b3"}  # protected, and the newest of the last hour
    # max_count counts the protected backup, so only it and the hourly representative stay.
    plan = RetentionPolicy(max_count=2, max_total_bytes=None).plan(items, protect=["/b/b3"])
    assert set(kept(plan)) == {"/b/b0", "/b/b3"}


def test_without_tiers_the_policy_is_unchanged():
    items = at(*range(0, 1500, 100))
    for count in (0, 1, 5, None):
        assert RetentionPolicy(max_count=count, max_total_bytes=None).plan(items) == RetentionPolicy(
            max_count=count, max_total_bytes=None, keep_hourly=0, keep_daily=0
        ).plan(items)


@pytest.mark.parametrize(
    "field, value, error",
    [("keep_hourly", -1, ValueError), ("keep_hourly", retention.MAX_TIER + 1, ValueError), ("keep_daily", None, TypeError),
     ("keep_daily", True, TypeError), ("keep_daily", 1.5, TypeError), ("day_offset", 86_401, ValueError),
     ("day_offset", -86_401, ValueError), ("day_offset", 1.0, TypeError), ("day_offset", False, TypeError)],
)
def test_tier_validation(field, value, error):
    with pytest.raises(error):
        RetentionPolicy(**{field: value})


def test_tier_boundaries():
    assert RetentionPolicy(keep_hourly=retention.MAX_TIER, keep_daily=0, day_offset=86_400).keep_hourly == retention.MAX_TIER
    assert RetentionPolicy(day_offset=-86_400).day_offset == -86_400


# ------------------------------------------------------------------ config


def test_new_settings_are_coerced():
    config, warnings = coerce_config(
        {"keepHourly": "12", "keepDaily": 99999, "trimSnapshots": "yes", "thoroughCheck": 1, "baselineBackup": "off"}
    )
    assert (config.keep_hourly, config.keep_daily) == (12, 3650)
    assert config.trim_snapshots and config.thorough_check and not config.baseline_backup
    assert warnings == ("keepDaily: 99999 is above the maximum 3650; using 3650",)
    assert AutosaveConfig.from_mapping(config.to_mapping()) == config


def test_history_description():
    assert AutosaveConfig().history_description == (
        "the newest 10 backups, one per hour for 24 hours and one per day for 7 days (at most 2048 MiB in total)"
    )
    assert AutosaveConfig(max_backups=1, keep_hourly=0, keep_daily=1, max_backup_mib=0).history_description == (
        "the newest 1 backup and one per day for 1 day (no size limit)"
    )
    assert AutosaveConfig(keep_hourly=1, keep_daily=0).history_description.startswith(
        "the newest 10 backups and one per hour for 1 hour ("
    )
    assert AutosaveConfig(keep_hourly=0, keep_daily=0).history_description == (
        "the newest 10 backups (at most 2048 MiB in total)"
    )


# ------------------------------------------------------------------ layout


def test_backup_file_names_for_project_files():
    assert backup_file_name("malware.exe") == "malware.exe.bndb"
    assert backup_file_name("analysis.bndb") == "analysis.bndb"
    assert backup_file_name("Analysis.BNDB") == "Analysis.bndb"
    assert backup_file_name('a:b/c\\d*e?"<>|\x01.bin') == "a_b_c_d_e______.bin.bndb"
    assert backup_file_name("  . ") == "database.bndb"
    assert backup_file_name("trailing. ") == "trailing.bndb"
    long = backup_file_name("é" * 300)
    assert long.endswith(".bndb") and len(long.encode("utf-8")) <= 205
    with pytest.raises(TypeError):
        backup_file_name(None)  # type: ignore[arg-type]


def test_safe_components():
    assert safe_component("6f0c1c8e-2a54-4d6b-9a39-0d9a5b1f7c11") == "6f0c1c8e-2a54-4d6b-9a39-0d9a5b1f7c11"
    for unsafe in ("", ".hidden", "a/b", "x" * 65, "café", "con:1"):
        assert safe_component(unsafe) == path_key(unsafe)
    with pytest.raises(TypeError):
        safe_component(5)  # type: ignore[arg-type]


def test_device_names_and_trailing_dots_are_not_used_as_folder_names(tmp_path):
    """A project file id such as NUL or abc. from someone else's project must not name a folder."""
    for unsafe in ("CON", "nul", "Com1", "LPT9", "aux.x", "PRN.backup.1", "abc.", "a..", "abc-1."):
        assert safe_component(unsafe) == path_key(unsafe)
    for portable in ("abc", "a.b", "console", "com10", "con1", "nul_", "file-uuid"):
        assert safe_component(portable) == portable
    project_dir = tmp_path / "Case.bnpr"
    internal = str(project_dir / "data" / "x")
    first = backup_dir_for(internal, "", ProjectLocation(str(project_dir), "p", "abc."))
    second = backup_dir_for(internal, "", ProjectLocation(str(project_dir), "p", "abc"))
    assert first != second and os.path.basename(second) == "abc"
    device = backup_dir_for(internal, str(tmp_path / "vault"), ProjectLocation(str(project_dir), "NUL", "COM1"))
    assert device == os.path.join(str(tmp_path / "vault"), f"project-{path_key('NUL')}", path_key("COM1"))


def test_project_location_validation():
    with pytest.raises(TypeError):
        ProjectLocation(None, "p", "f")  # type: ignore[arg-type]
    for bad in (("", "p", "f"), ("/x", " ", "f"), ("/x", "p", "a\x00b")):
        with pytest.raises(ValueError):
            ProjectLocation(*bad)


def test_project_backups_stay_outside_the_project(tmp_path):
    project_dir = tmp_path / "Case.bnpr"
    internal = str(project_dir / "data" / "4c" / "4c9a01e2b7d34f0e")
    location = ProjectLocation(str(project_dir), "project-uuid", "file-uuid")
    default = backup_dir_for(internal, "", location)
    assert default == os.path.join(str(project_dir) + PROJECT_BACKUP_SUFFIX, "file-uuid")
    assert not default.startswith(str(project_dir) + os.sep)
    configured = backup_dir_for(internal, str(tmp_path / "vault"), location)
    assert configured == os.path.join(str(tmp_path / "vault"), "project-project-uuid", "file-uuid")
    relative = backup_dir_for(internal, "vault", location)
    assert relative == os.path.join(str(tmp_path / "vault"), "project-project-uuid", "file-uuid")
    odd = backup_dir_for(internal, "", ProjectLocation(str(project_dir), "p", "../../escape"))
    assert os.path.dirname(odd) == str(project_dir) + PROJECT_BACKUP_SUFFIX
    with pytest.raises(TypeError):
        backup_dir_for(internal, "", "not a location")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        backup_dir_for(internal, "x\x00", location)


def test_project_backup_folder_with_an_unusable_home(tmp_path, monkeypatch):
    from autosave.core import layout

    def broken(path):
        raise KeyError("HOME")

    monkeypatch.setattr(layout.os.path, "expanduser", broken)
    with pytest.raises(ValueError, match="not a usable path"):
        backup_dir_for(str(tmp_path / "x"), "~/vault", ProjectLocation(str(tmp_path / "p"), "p", "f"))


# --------------------------------------------------------------- scheduler


def test_backup_requests_from_idle():
    scheduler = AutosaveScheduler(SchedulerConfig(interval=60))
    scheduler.request_backup()
    assert scheduler.backup_requested
    assert scheduler.tick(0.0, False, True) is Action.BACKUP  # analysis does not matter for a copy
    assert scheduler.state is State.BACKING_UP and not scheduler.backup_requested
    assert scheduler.tick(1.0, True, False) is Action.NONE  # nothing new while it runs
    scheduler.backup_finished(2.0, True)
    assert scheduler.state is State.IDLE and scheduler.backups == 1


def test_a_backup_request_keeps_a_pending_save_on_schedule():
    scheduler = AutosaveScheduler(SchedulerConfig(interval=60))
    scheduler.tick(0.0, True, False)
    assert scheduler.due == 60.0
    scheduler.request_backup()
    assert scheduler.tick(10.0, True, False) is Action.BACKUP
    scheduler.backup_finished(11.0, False)
    assert scheduler.state is State.WAITING and scheduler.due == 60.0 and scheduler.backup_failures == 1
    assert scheduler.tick(60.0, True, False) is Action.SAVE


def test_a_save_covers_a_pending_backup_request_only_when_it_backs_up():
    with_backups = AutosaveScheduler(SchedulerConfig(backups=True))
    with_backups.request_backup()
    with_backups.request_save()
    assert with_backups.tick(0.0, False, False) is Action.SAVE and not with_backups.backup_requested
    assert with_backups.save_finished(1.0, True) is Action.BACKUP
    without = AutosaveScheduler(SchedulerConfig(backups=False))
    without.request_backup()
    without.request_save()
    assert without.tick(0.0, False, False) is Action.SAVE and without.backup_requested
    assert without.save_finished(1.0, True) is Action.NONE
    assert without.tick(2.0, False, False) is Action.BACKUP
