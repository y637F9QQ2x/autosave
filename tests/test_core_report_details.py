"""The status report: local and relative times, sizes, backups on disk, notes and
files that are not autosaved."""

from __future__ import annotations

import dataclasses
from datetime import timedelta, timezone

import pytest

from autosave.core.report import (
    describe_state,
    format_age,
    format_duration,
    format_local_time,
    format_size,
    format_when,
    render_markdown,
    render_text,
)
from autosave.core.retention import BackupInfo
from autosave.core.session import BackupSummary, SessionStatus

NOW = 1_800_000_000.0  # 2027-01-15T08:00:00Z
TOKYO = timezone(timedelta(hours=9))

BASE = SessionStatus(
    name="sample.exe.bndb", automatic=True, state="idle", suspended=None, modified=False,
    database_path="C:\\work\\sample.exe.bndb", backup_directory="C:\\work\\sample.exe.bndb.backups",
    seconds_until_save=None, last_save=NOW - 180, last_backup="C:\\work\\b\\x.bndb", saves=1, save_failures=0,
    backups=1, backup_failures=0, deferrals=0, last_error=None, finished=False, last_backup_time=NOW - 170,
)


def status(**changes) -> SessionStatus:
    return dataclasses.replace(BASE, **changes)


def summary(*ages: float) -> BackupSummary:
    items = tuple(BackupInfo(f"/b/{index}", 1024 * 1024, NOW - age) for index, age in enumerate(ages))
    return BackupSummary(count=len(items), total_bytes=len(items) * 1024 * 1024, oldest=NOW - max(ages),
                         newest=NOW - min(ages), items=items)


@pytest.mark.parametrize(
    "seconds, text",
    [(None, "-"), (0.4, "just now"), (-30, "just now"), (1, "1 s ago"), (180, "3 min ago"), (7200, "2 h ago"),
     (3 * 86400, "3 days ago"), (2 * 86400 + 3600, "2 days 1 h ago"), (float("nan"), "-"), (float("inf"), "-"),
     ("soon", "-"), (10**400, "-")],
)
def test_format_age(seconds, text):
    assert format_age(seconds) == text


@pytest.mark.parametrize(
    "size, text",
    [(None, "-"), (-1, "-"), (True, "-"), (1.5, "-"), (0, "0 B"), (1023, "1023 B"), (1024, "1.0 KiB"),
     (5 * 1024 * 1024, "5.0 MiB"), (3 * 1024**3, "3.00 GiB")],
)
def test_format_size(size, text):
    assert format_size(size) == text


def test_long_durations_are_shown_in_days():
    assert format_duration(47 * 3600) == "47 h"
    assert format_duration(48 * 3600) == "2 days"


def test_local_times():
    assert format_local_time(None) == "never"
    assert format_local_time(NOW - 60, now=NOW, tz=TOKYO) == "16:59:00"  # same local day: clock only
    assert format_local_time(NOW - 18 * 3600, now=NOW, tz=TOKYO) == "2027-01-14 23:00:00"
    assert format_local_time(NOW, tz=timezone.utc) == "2027-01-15 08:00:00"  # no "now": full date
    assert format_local_time(float("nan")) == "unknown"
    assert format_local_time(1e300) == "unknown"
    assert ":" in format_local_time(NOW)  # the local zone of this machine


def test_relative_times():
    assert format_when(None) == "never"
    assert format_when(NOW - 180, now=NOW, tz=TOKYO) == "3 min ago (16:57:00)"
    assert format_when(NOW, tz=timezone.utc) == "2027-01-15 08:00:00"
    assert format_when(float("nan"), now=NOW) == "unknown"
    assert format_when(NOW, now="later", tz=timezone.utc) == "2027-01-15 08:00:00"  # type: ignore[arg-type]


def test_paused_states():
    assert describe_state(status(held=True)) == "paused (Pause All Files)"
    assert describe_state(status(held=True, suspended="closing")) == "paused (closing)"
    assert describe_state(status(suspended="other")) == "paused (other)"


@pytest.mark.parametrize(
    "state, label",
    [("off", "turned off"), ("too_large", "skipped: database too large"), ("no_space", "skipped: drive almost full"),
     ("failed", "last one failed"), ("cancelled", "last one cancelled")],
)
def test_backup_states_in_the_table(state, label):
    text = render_markdown([status(backup_state=state, backup_note="Why it happened.", inventory=summary(60))],
                           now=NOW, tz=timezone.utc)
    assert f"| 1 made, 1 kept; {label} |" in text
    assert "* Backups: Why it happened\\." in text


def test_backups_on_disk_and_details():
    text = render_markdown([status(inventory=summary(60, 3 * 86400), baseline="C:\\b\\first.bndb")],
                           now=NOW, tz=timezone.utc)
    assert "| 1 made, 2 kept |" in text
    assert ("* Backups on disk: 2 \\(2\\.0 MiB\\), newest 1 min ago \\(07:59:00\\), "
            "oldest 3 days ago \\(2027\\-01\\-12 08:00:00\\)") in text
    assert "* Last backup: C:\\\\work\\\\b\\\\x\\.bndb \\(2 min 50 s ago \\(07:57:10\\)\\)" in text
    assert "* Backup from before the first autosave: C:\\\\b\\\\first\\.bndb" in text
    assert "* Backups made this session: 1 \\(0 failed\\)" in text
    single = render_markdown([status(inventory=summary(60))], now=NOW, tz=timezone.utc)
    assert "* Backups on disk: 1 \\(1\\.0 MiB\\), newest 1 min ago \\(07:59:00\\)\n" in single
    empty = render_markdown([status(inventory=BackupSummary(0, 0, None, None))], now=NOW)
    assert "* Backups on disk: none yet" in empty
    assert "Backups on disk" not in render_markdown([status()], now=NOW)


def test_notes_history_and_files_that_are_not_autosaved():
    others = [("lib|x.so", "Start Automatically is off for it. Use Plugins > Autosave > Enable for This File.")]
    text = render_markdown([], notes=["Keep Rolling Backups is off: no backups are made."], others=others,
                           history="the newest 10 backups (no size limit)", interval=60)
    assert text.startswith("# Autosave\n\nAutosave is not active for any open file.\n"
                           "Keep Rolling Backups is off: no backups are made.\n"
                           "Files with unsaved changes are saved 1 min after the first change.\n"
                           "Backups kept per database: the newest 10 backups (no size limit).\n")
    assert "| lib\\|x\\.so | not autosaved | \\- | \\- | \\- |" in text
    assert "## lib\\|x\\.so\n\n* Not autosaved: Start Automatically is off for it\\. Use Plugins &gt; Autosave" in text
    plain = render_text([status(inventory=summary(5))], others=others, now=NOW, tz=timezone.utc,
                        notes=["A note."], history="h")
    assert "Autosave is active for 1 file.\nA note.\nBackups kept per database: h.\n" in plain
    assert "  Last save: 3 min ago (07:57:00)\n  Backups: 1 made, 1 kept\n" in plain
    assert "lib|x.so\n  Status: not autosaved\n  Why: Start Automatically is off" in plain
