"""The status report shown by the "Show Status" command (Markdown and plain text).

Times are shown the way people think about them when they wonder how much work
they could lose: relative to now and in local time ("3 min ago (18:30:45)").
Backup file names keep UTC, which sorts correctly everywhere.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone, tzinfo
from types import MappingProxyType
from typing import Sequence

from .status import BackupSummary, SessionStatus

__all__ = [
    "describe_state",
    "escape_markdown",
    "format_age",
    "format_duration",
    "format_local_time",
    "format_size",
    "format_time",
    "format_when",
    "render_markdown",
    "render_text",
]

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_MARKDOWN_PUNCTUATION = frozenset("\\`*_{}[]()#+-.!|~")
_STATES = MappingProxyType(
    {
        "idle": "no unsaved changes",
        "waiting": "save scheduled",
        "saving": "saving",
        "backing_up": "backing up",
    }
)
_SUSPENSIONS = MappingProxyType({"closing": "closing"})
_BACKUP_STATES = MappingProxyType(
    {
        "off": "turned off",
        "too_large": "skipped: database too large",
        "no_space": "skipped: drive almost full",
        "failed": "last one failed",
        "cancelled": "last one cancelled",
    }
)


def escape_markdown(text: object) -> str:
    """Text that renders literally in Markdown (and cannot inject HTML)."""
    out = []
    for char in str(text):
        if char == "&":
            out.append("&amp;")
        elif char == "<":
            out.append("&lt;")
        elif char == ">":
            out.append("&gt;")
        elif char in _MARKDOWN_PUNCTUATION:
            out.append("\\" + char)
        elif char in "\r\n\t":
            out.append(" ")
        else:
            out.append(char)
    return "".join(out)


def format_duration(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    try:
        total = max(0, int(round(float(seconds))))
    except (OverflowError, ValueError, TypeError):
        return "-"
    if total < 60:
        return f"{total} s"
    minutes, rest = divmod(total, 60)
    if minutes < 60:
        return f"{minutes} min {rest} s" if rest else f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours} h {minutes} min" if minutes else f"{hours} h"
    days, hours = divmod(hours, 24)
    return f"{days} days {hours} h" if hours else f"{days} days"


def format_age(seconds: float | None) -> str:
    """``"3 min ago"``; ``"just now"`` under a second (and for times in the future)."""
    try:
        value = float(seconds)  # type: ignore[arg-type]
    except (OverflowError, ValueError, TypeError):
        return "-"
    if value != value or value in (float("inf"), float("-inf")):
        return "-"
    if value < 1:
        return "just now"
    return f"{format_duration(value)} ago"


def format_size(size: int | None) -> str:
    if size is None or isinstance(size, bool) or not isinstance(size, int) or size < 0:
        return "-"
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KiB"
    if size < 1024**3:
        return f"{size / 1024 ** 2:.1f} MiB"
    return f"{size / 1024 ** 3:.2f} GiB"


def format_time(timestamp: float | None) -> str:
    """A wall-clock time as ``YYYY-MM-DD HH:MM:SS UTC``."""
    if timestamp is None:
        return "never"
    try:
        moment = _EPOCH + timedelta(seconds=float(timestamp))
    except (OverflowError, ValueError, TypeError):
        return "unknown"
    return (
        f"{moment.year:04d}-{moment.month:02d}-{moment.day:02d} "
        f"{moment.hour:02d}:{moment.minute:02d}:{moment.second:02d} UTC"
    )


def _moment(timestamp: float, tz: tzinfo | None) -> datetime | None:
    try:
        moment = _EPOCH + timedelta(seconds=float(timestamp))
        return moment.astimezone(tz) if tz is not None else moment.astimezone()
    except (OverflowError, ValueError, TypeError, OSError):
        return None


def format_local_time(timestamp: float | None, *, now: float | None = None, tz: tzinfo | None = None) -> str:
    """``HH:MM:SS`` when ``timestamp`` is on the same (local) day as ``now``, else
    ``YYYY-MM-DD HH:MM:SS``.  ``tz`` defaults to the local time zone."""
    if timestamp is None:
        return "never"
    moment = _moment(timestamp, tz)
    if moment is None:
        return "unknown"
    clock = f"{moment.hour:02d}:{moment.minute:02d}:{moment.second:02d}"
    today = _moment(now, tz) if now is not None else None
    if today is not None and today.date() == moment.date():
        return clock
    return f"{moment.year:04d}-{moment.month:02d}-{moment.day:02d} {clock}"


def format_when(timestamp: float | None, *, now: float | None = None, tz: tzinfo | None = None) -> str:
    """``"3 min ago (18:30:45)"``, or only the local time when ``now`` is unknown."""
    if timestamp is None:
        return "never"
    local = format_local_time(timestamp, now=now, tz=tz)
    if now is None or local == "unknown":
        return local
    try:
        age = format_age(float(now) - float(timestamp))
    except (OverflowError, ValueError, TypeError):
        return local
    return f"{age} ({local})"


def describe_state(status: SessionStatus) -> str:
    if status.finished:
        return "stopped"
    if status.suspended:
        return f"paused ({_SUSPENSIONS.get(status.suspended, status.suspended)})"
    if status.held:
        return "paused (Pause All Files)"
    if status.database_path is None and status.modified and status.state == "idle":
        return "unsaved changes, no database"
    text = _STATES.get(status.state, status.state)
    if not status.automatic:
        return f"one-off save: {text}"
    return text


def _next_save(status: SessionStatus) -> str:
    if status.state != "waiting" or status.seconds_until_save is None:
        return "-"
    if status.seconds_until_save <= 0:
        return "now"
    return f"in {format_duration(status.seconds_until_save)}"


def _backups_cell(status: SessionStatus) -> str:
    text = f"{status.backups} made"
    if status.inventory is not None:
        text += f", {status.inventory.count} kept"
    label = _BACKUP_STATES.get(status.backup_state or "")
    return f"{text}; {label}" if label else text


def _inventory(summary: BackupSummary | None, now: float | None, tz: tzinfo | None) -> str:
    if summary is None:
        return "unknown"
    if not summary.count:
        return "none yet"
    text = f"{summary.count} ({format_size(summary.total_bytes)}), newest {format_when(summary.newest, now=now, tz=tz)}"
    if summary.count > 1:
        text += f", oldest {format_when(summary.oldest, now=now, tz=tz)}"
    return text


def _details(status: SessionStatus, now: float | None, tz: tzinfo | None) -> list[tuple[str, str]]:
    rows = [
        ("Database", status.database_path or "none yet"),
        ("Backup folder", status.backup_directory or "-"),
    ]
    if status.inventory is not None:
        on_disk = _inventory(status.inventory, now, tz)
        dropped = status.size_limited
        if dropped > 0:
            several = dropped != 1
            on_disk += (
                f"; size limit reached, history shortened ({dropped} backup{'s' if several else ''} "
                f"the retention settings would keep {'were' if several else 'was'} removed)"
            )
        rows.append(("Backups on disk", on_disk))
    if status.backup_note:
        rows.append(("Backups", status.backup_note))
    last = status.last_backup or "none"
    if status.last_backup and status.last_backup_time is not None:
        last = f"{status.last_backup} ({format_when(status.last_backup_time, now=now, tz=tz)})"
    rows.append(("Last backup", last))
    if status.baseline:
        rows.append(("Backup from before the first autosave", status.baseline))
    rows += [
        ("Saves", f"{status.saves} ({status.save_failures} failed)"),
        ("Backups made this session", f"{status.backups} ({status.backup_failures} failed)"),
    ]
    if status.deferrals:
        rows.append(("Postponements of the pending save", str(status.deferrals)))
    if status.last_error:
        rows.append(("Last problem", status.last_error))
    return rows


def _summary(statuses: Sequence[SessionStatus]) -> str:
    count = len(statuses)
    if not count:
        return "Autosave is not active for any open file."
    return f"Autosave is active for {count} file{'s' if count != 1 else ''}."


def _preamble(
    statuses: Sequence[SessionStatus], interval: int | None, notes: Sequence[str], history: str | None
) -> list[str]:
    lines = [_summary(statuses)]
    lines += [str(note) for note in notes]
    if interval is not None:
        lines.append(f"Files with unsaved changes are saved {format_duration(interval)} after the first change.")
    if history:
        lines.append(f"Backups kept per database: {history}.")
    return lines


def render_markdown(
    statuses: Sequence[SessionStatus],
    *,
    interval: int | None = None,
    now: float | None = None,
    tz: tzinfo | None = None,
    notes: Sequence[str] = (),
    others: Sequence[tuple[str, str]] = (),
    history: str | None = None,
) -> str:
    """The report as Markdown.

    ``now`` (POSIX seconds) makes times relative, ``tz`` sets the time zone of
    local times (default: the local one), ``notes`` are extra lines under the
    summary, ``others`` are ``(name, reason)`` of open files that are not
    autosaved, and ``history`` describes how many backups are kept.
    """
    lines = ["# Autosave", ""]
    lines += _preamble(statuses, interval, notes, history)  # fixed texts written by Autosave
    if statuses or others:
        lines += [
            "",
            "| File | Status | Next save | Last save | Backups |",
            "| --- | --- | --- | --- | --- |",
        ]
        for status in statuses:
            cells = (
                status.name,
                describe_state(status),
                _next_save(status),
                format_when(status.last_save, now=now, tz=tz),
                _backups_cell(status),
            )
            lines.append("| " + " | ".join(escape_markdown(cell) for cell in cells) + " |")
        for name, _ in others:
            cells = (name, "not autosaved", "-", "-", "-")
            lines.append("| " + " | ".join(escape_markdown(cell) for cell in cells) + " |")
        for status in statuses:
            lines += ["", f"## {escape_markdown(status.name)}", ""]
            lines += [f"* {label}: {escape_markdown(value)}" for label, value in _details(status, now, tz)]
        for name, reason in others:
            lines += ["", f"## {escape_markdown(name)}", "", f"* Not autosaved: {escape_markdown(reason)}"]
    return "\n".join(lines) + "\n"


def render_text(
    statuses: Sequence[SessionStatus],
    *,
    interval: int | None = None,
    now: float | None = None,
    tz: tzinfo | None = None,
    notes: Sequence[str] = (),
    others: Sequence[tuple[str, str]] = (),
    history: str | None = None,
) -> str:
    """The report as plain text (same arguments as :func:`render_markdown`)."""
    lines = ["Autosave", ""] + _preamble(statuses, interval, notes, history)
    for status in statuses:
        lines += [
            "",
            status.name,
            f"  Status: {describe_state(status)}",
            f"  Next save: {_next_save(status)}",
            f"  Last save: {format_when(status.last_save, now=now, tz=tz)}",
            f"  Backups: {_backups_cell(status)}",
        ]
        lines += [f"  {label}: {value}" for label, value in _details(status, now, tz)]
    for name, reason in others:
        lines += ["", name, "  Status: not autosaved", f"  Why: {reason}"]
    return "\n".join(lines) + "\n"
