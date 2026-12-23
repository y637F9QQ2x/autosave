"""RetentionPlan.dropped_by_size: backups the tiers wanted that the size limit removed,
and how the status report shows a shortened history."""

from __future__ import annotations

import dataclasses

from autosave.core.report import render_markdown, render_text
from autosave.core.retention import BackupInfo, RetentionPlan, RetentionPolicy
from autosave.core.status import BackupSummary, SessionStatus

HOUR = 3600
DAY = 86_400
NOW = 1_800_000_000.0  # 2027-01-15T08:00:00Z
MIB = 1024 * 1024


def backup(age: float, size: int = MIB, name: str | None = None) -> BackupInfo:
    return BackupInfo(name or f"/b/{int(age)}", size, NOW - age)


def test_plan_without_a_size_problem_drops_nothing():
    backups = [backup(60 * index) for index in range(5)]
    assert RetentionPolicy(max_count=3, max_total_bytes=None).plan(backups).dropped_by_size == 0
    plan = RetentionPolicy(max_count=3, max_total_bytes=10 * MIB).plan(backups)
    assert plan.dropped_by_size == 0 and len(plan.delete) == 2  # removed by the count, not the size
    assert RetentionPolicy().plan([]).dropped_by_size == 0


def test_default_field_keeps_plans_comparable():
    assert RetentionPlan(keep=(), delete=()) == RetentionPlan(keep=(), delete=(), dropped_by_size=0)
    assert RetentionPlan(keep=(), delete=()).dropped_by_size == 0


def test_size_limit_counts_every_wanted_backup_it_removes():
    # 10 newest wanted plus hourly/daily picks; only 3 fit in the limit.
    backups = [backup(60 * index) for index in range(10)]
    backups += [backup(HOUR * hours + 30) for hours in range(1, 24)]
    backups += [backup(DAY * days + 45) for days in range(1, 7)]
    policy = RetentionPolicy(max_count=10, max_total_bytes=3 * MIB, keep_hourly=24, keep_daily=7)
    unlimited = dataclasses.replace(policy, max_total_bytes=None)
    wanted = len(unlimited.plan(backups, now=NOW).keep)
    plan = policy.plan(backups, now=NOW)
    assert len(plan.keep) == 3
    assert plan.dropped_by_size == wanted - 3
    assert plan.dropped_by_size <= len(plan.delete)
    # The same backups as before the field existed are kept and deleted.
    assert [b.path for b in plan.keep] == ["/b/0", "/b/60", "/b/120"]


def test_unwanted_backups_are_not_counted_as_dropped_by_size():
    backups = [backup(60 * index) for index in range(6)]
    plan = RetentionPolicy(max_count=4, max_total_bytes=2 * MIB).plan(backups)
    # Four wanted, two fit: two dropped by size; the other two were never wanted.
    assert len(plan.keep) == 2 and len(plan.delete) == 4 and plan.dropped_by_size == 2
    assert plan.size_dropped == {"/b/120", "/b/180"}


def test_size_dropped_names_exactly_the_counted_backups():
    backups = [backup(0, 3 * MIB, "/b/new"), backup(60), backup(120), backup(180)]
    plan = RetentionPolicy(max_count=3, max_total_bytes=3 * MIB).plan(backups, protect=["/b/new"])
    assert plan.size_dropped == {"/b/60", "/b/120"} and len(plan.size_dropped) == plan.dropped_by_size
    assert plan.size_dropped <= {b.path for b in plan.delete}
    assert RetentionPolicy(max_count=2).plan(backups).size_dropped == frozenset()


def test_protected_backups_take_the_room_and_are_not_counted():
    backups = [backup(0, 3 * MIB, "/b/new"), backup(60), backup(120)]
    plan = RetentionPolicy(max_count=3, max_total_bytes=3 * MIB).plan(backups, protect=["/b/new"])
    assert [b.path for b in plan.keep] == ["/b/new"]
    assert plan.dropped_by_size == 2


def test_a_backup_that_does_not_fit_stops_the_history_even_if_a_smaller_older_one_would():
    backups = [backup(0, MIB), backup(60, 5 * MIB), backup(120, 1)]
    plan = RetentionPolicy(max_count=3, max_total_bytes=2 * MIB).plan(backups)
    assert [b.path for b in plan.keep] == ["/b/0"] and plan.dropped_by_size == 2


BASE = SessionStatus(
    name="sample.exe.bndb", automatic=True, state="idle", suspended=None, modified=False,
    database_path="/w/sample.exe.bndb", backup_directory="/w/sample.exe.bndb.backups",
    seconds_until_save=None, last_save=NOW - 180, last_backup="/w/b/x.bndb", saves=1, save_failures=0,
    backups=1, backup_failures=0, deferrals=0, last_error=None, finished=False, last_backup_time=NOW - 170,
)
SUMMARY = BackupSummary(count=1, total_bytes=MIB, oldest=NOW - 60, newest=NOW - 60, items=(backup(60),))


def test_status_defaults_to_no_size_limit_problem():
    assert BASE.size_limited == 0
    text = render_text([dataclasses.replace(BASE, inventory=SUMMARY)], now=NOW)
    assert "size limit" not in text


def test_report_says_when_the_size_limit_shortened_the_history():
    many = dataclasses.replace(BASE, inventory=SUMMARY, size_limited=4)
    text = render_text([many], now=NOW)
    line = [row for row in text.splitlines() if row.strip().startswith("Backups on disk:")][0]
    assert line.endswith(
        "; size limit reached, history shortened (4 backups the retention settings would keep were removed)"
    )
    markdown = render_markdown([many], now=NOW)
    assert "size limit reached, history shortened \\(4 backups the retention settings would keep were removed\\)" in markdown
    one = render_text([dataclasses.replace(BASE, inventory=SUMMARY, size_limited=1)], now=NOW)
    assert "(1 backup the retention settings would keep was removed)" in one


def test_report_without_inventory_shows_no_size_note():
    assert "size limit" not in render_text([dataclasses.replace(BASE, size_limited=3)], now=NOW)
