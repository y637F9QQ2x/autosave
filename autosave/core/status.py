"""What Status displays show about an autosaved file (plain data, no file access)."""

from __future__ import annotations

from dataclasses import dataclass

from .retention import BackupInfo

__all__ = ["AUTO", "USER", "BackupSummary", "SessionStatus", "summarize_backups"]

AUTO = "auto"
"""Origin of a session started because the file was opened (Start Automatically)."""
USER = "user"
"""Origin of a session the user started (Enable for This File, or a one-off save)."""


@dataclass(frozen=True)
class BackupSummary:
    """The backups of one database that are on disk right now."""

    count: int
    total_bytes: int
    oldest: float | None
    newest: float | None
    items: tuple[BackupInfo, ...] = ()
    """Newest first."""


@dataclass(frozen=True)
class SessionStatus:
    """A consistent snapshot of a session for status displays."""

    name: str
    automatic: bool
    state: str
    suspended: str | None
    modified: bool
    database_path: str | None
    backup_directory: str | None
    seconds_until_save: float | None
    last_save: float | None
    """Wall-clock time (POSIX seconds) of the last successful save."""
    last_backup: str | None
    saves: int
    save_failures: int
    backups: int
    """Backups made by this session (since the file was opened)."""
    backup_failures: int
    deferrals: int
    last_error: str | None
    finished: bool
    backup_state: str | None = None
    """Why backups are not being made: ``"off"``, ``"too_large"``, ``"no_space"``,
    ``"failed"`` or ``"cancelled"`` (``None`` when the last backup worked)."""
    backup_note: str | None = None
    """A sentence explaining :attr:`backup_state`."""
    baseline: str | None = None
    """The backup of the database as it was before this session first saved it."""
    held: bool = False
    """Paused with Pause All Files."""
    origin: str = USER
    inventory: BackupSummary | None = None
    """The backups on disk (only filled in when asked for)."""
    last_backup_time: float | None = None
    """Wall-clock time of the last backup this session made."""
    size_limited: int = 0
    """Backups the retention tiers wanted that the last pruning removed to stay
    within the backup size limit (0 when the size limit removed nothing)."""


def summarize_backups(backups: list[BackupInfo]) -> BackupSummary:
    """Totals of ``backups`` (as :func:`~..storage.rotation.list_backups` returns them, oldest first)."""
    items = tuple(sorted(backups, key=lambda backup: (backup.timestamp, backup.path), reverse=True))
    if not items:
        return BackupSummary(count=0, total_bytes=0, oldest=None, newest=None, items=())
    return BackupSummary(
        count=len(items),
        total_bytes=sum(backup.size for backup in items),
        oldest=items[-1].timestamp,
        newest=items[0].timestamp,
        items=items,
    )
