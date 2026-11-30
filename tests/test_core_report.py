"""The status report: escaping, durations, times and the rendered documents."""

from __future__ import annotations

import dataclasses
from datetime import timezone

import pytest

from autosave.core.report import (
    describe_state,
    escape_markdown,
    format_duration,
    format_time,
    render_markdown,
    render_text,
)
from autosave.core.session import SessionStatus

BASE = SessionStatus(
    name="sample.exe.bndb",
    automatic=True,
    state="waiting",
    suspended=None,
    modified=True,
    database_path="C:\\work\\sample.exe.bndb",
    backup_directory="C:\\work\\sample.exe.bndb.backups",
    seconds_until_save=252.0,
    last_save=1_234_567_890.0,
    last_backup="C:\\work\\sample.exe.bndb.backups\\sample.exe.20090213T233130.000Z.bndb",
    saves=3,
    save_failures=1,
    backups=2,
    backup_failures=0,
    deferrals=0,
    last_error=None,
    finished=False,
)


def status(**changes) -> SessionStatus:
    return dataclasses.replace(BASE, **changes)


def test_escape_markdown():
    assert escape_markdown("plain text 123") == "plain text 123"
    assert escape_markdown("a|b*c_d`e") == "a\\|b\\*c\\_d\\`e"
    assert escape_markdown("[x](y) #h !i ~j +k -l .m {n}") == "\\[x\\]\\(y\\) \\#h \\!i \\~j \\+k \\-l \\.m \\{n\\}"
    assert escape_markdown("<script>&") == "&lt;script&gt;&amp;"
    assert escape_markdown("C:\\x") == "C:\\\\x"
    assert escape_markdown("line\nbreak\tand\rmore") == "line break and more"
    assert escape_markdown(42) == "42"


@pytest.mark.parametrize(
    "seconds, text",
    [(None, "-"), (0, "0 s"), (0.4, "0 s"), (59.6, "1 min"), (59, "59 s"), (60, "1 min"), (61, "1 min 1 s"),
     (3599, "59 min 59 s"), (3600, "1 h"), (3660, "1 h 1 min"), (90061, "25 h 1 min"), (-5, "0 s"),
     (float("nan"), "-"), (float("inf"), "-"), ("x", "-")],
)
def test_format_duration(seconds, text):
    assert format_duration(seconds) == text


def test_format_time():
    assert format_time(None) == "never"
    assert format_time(0) == "1970-01-01 00:00:00 UTC"
    assert format_time(1_234_567_890) == "2009-02-13 23:31:30 UTC"
    assert format_time(2_147_483_647.9) == "2038-01-19 03:14:07 UTC"
    assert format_time(float("nan")) == "unknown"
    assert format_time(1e300) == "unknown"
    assert format_time("soon") == "unknown"  # type: ignore[arg-type]


def test_describe_state():
    assert describe_state(BASE) == "save scheduled"
    assert describe_state(status(state="idle", modified=False)) == "no unsaved changes"
    assert describe_state(status(state="saving")) == "saving"
    assert describe_state(status(state="backing_up")) == "backing up"
    assert describe_state(status(state="mystery")) == "mystery"
    assert describe_state(status(finished=True)) == "stopped"
    assert describe_state(status(suspended="closing")) == "paused (closing)"
    assert describe_state(status(automatic=False, state="saving")) == "one-off save: saving"
    assert describe_state(status(database_path=None, state="idle")) == "unsaved changes, no database"


def test_render_markdown():
    text = render_markdown([BASE, status(name="a|b.bndb", state="idle", seconds_until_save=None, last_save=None,
                                         backups=0, last_error="Backup failed: disk full", deferrals=4,
                                         database_path=None, backup_directory=None, last_backup=None)],
                           interval=300, now=1_234_567_890.0 + 180, tz=timezone.utc)
    assert text.startswith("# Autosave\n\nAutosave is active for 2 files.\n")
    assert "Files with unsaved changes are saved 5 min after the first change." in text
    assert "| File | Status | Next save | Last save | Backups |" in text
    # The last save is relative and in local time (UTC here); "made" counts this session's backups.
    assert "| sample\\.exe\\.bndb | save scheduled | in 4 min 12 s | 3 min ago \\(23:31:30\\) | 2 made |" in text
    assert "| a\\|b\\.bndb | unsaved changes, no database | \\- | never | 0 made |" in text
    assert "## a\\|b\\.bndb" in text
    assert "* Database: none yet" in text
    assert "* Last problem: Backup failed: disk full" in text
    assert "* Postponements of the pending save: 4" in text
    assert "* Saves: 3 \\(1 failed\\)" in text
    assert text.endswith("\n")


def test_render_markdown_without_sessions():
    assert render_markdown([]) == "# Autosave\n\nAutosave is not active for any open file.\n"


def test_render_text():
    text = render_text([BASE, status(name="due.bndb", seconds_until_save=0.0)], interval=60)
    assert text.startswith("Autosave\n\nAutosave is active for 2 files.\n")
    assert "Files with unsaved changes are saved 1 min after the first change." in text
    assert "sample.exe.bndb\n  Status: save scheduled\n  Next save: in 4 min 12 s\n" in text
    assert "  Next save: now\n" in text
    assert "  Database: C:\\work\\sample.exe.bndb\n" in text
    assert render_text([status()], interval=None).startswith("Autosave\n\nAutosave is active for 1 file.\n")
