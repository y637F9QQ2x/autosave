"""Which backups to keep: the newest ones, thinned older ones, within a size limit.

Three tiers decide which backups are wanted: the newest ``max_count`` backups,
the newest backup of each of the last ``keep_hourly`` hours, and the newest backup
of each of the last ``keep_daily`` days (both measured back from the newest
backup, so a database that was not touched for a while keeps its history).  This
is the usual "grandfather-father-son" thinning: recent work is kept in full
detail, older work at a coarser grain.  The total size limit then applies to the
wanted backups from the newest to the oldest.

A backup named more than :data:`CLOCK_SKEW_TOLERANCE` after the current time
(made while the system clock was ahead) does not move the tiers into the future
when the caller passes the current time: they are then measured back from at
most that much after it, so one such backup cannot thin away the history.  Such
backups also rank after the plausible ones for the ``max_count`` slots and the
size limit, and only their hour or day of the tiers' reference can want them.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable

__all__ = [
    "CLOCK_SKEW_TOLERANCE",
    "MAX_BACKUPS",
    "MAX_BYTES",
    "MAX_DAY_OFFSET",
    "MAX_TIER",
    "BackupInfo",
    "RetentionPlan",
    "RetentionPolicy",
]

MAX_BYTES = 2**63 - 1
MAX_BACKUPS = 1_000_000
"""Hard cap on the number of backups a policy accepts and on ``max_count``."""
MAX_TIER = 100_000
"""Upper bound of ``keep_hourly`` and ``keep_daily``."""
MAX_DAY_OFFSET = 86_400
"""Largest ``day_offset`` (seconds east or west of UTC)."""
CLOCK_SKEW_TOLERANCE = 3600.0
"""Seconds a backup may be named after the current time and still count as the
newest one (the system clock was turned back a little since it was made).  A
backup named further ahead neither anchors the retention tiers nor the names of
new backups."""
_HOUR = 3600
_DAY = 86_400


@dataclass(frozen=True)
class BackupInfo:
    """One backup file: its path, size in bytes and time (POSIX seconds)."""

    path: str
    size: int
    timestamp: float

    def __post_init__(self) -> None:
        if not isinstance(self.path, str):
            raise TypeError("path must be a str")
        if not self.path or "\x00" in self.path:
            raise ValueError("path must be a non-empty string without NUL characters")
        if isinstance(self.size, bool) or not isinstance(self.size, int):
            raise TypeError("size must be an int")
        if not 0 <= self.size <= MAX_BYTES:
            raise ValueError("size must be between 0 and 2**63 - 1")
        if isinstance(self.timestamp, bool) or not isinstance(self.timestamp, (int, float)):
            raise TypeError("timestamp must be a number")
        try:
            timestamp = float(self.timestamp)
        except OverflowError:
            raise ValueError("timestamp must be finite") from None
        if not math.isfinite(timestamp):
            raise ValueError("timestamp must be finite")
        object.__setattr__(self, "size", int(self.size))
        object.__setattr__(self, "timestamp", timestamp)


@dataclass(frozen=True)
class RetentionPlan:
    """The outcome of :meth:`RetentionPolicy.plan`."""

    keep: tuple[BackupInfo, ...]
    """Kept backups, newest first."""
    delete: tuple[BackupInfo, ...]
    """Backups to delete, oldest first."""
    dropped_by_size: int = 0
    """How many of the deleted backups the tiers wanted but the size limit did
    not leave room for (0 when the size limit removed nothing)."""
    size_dropped: frozenset[str] = frozenset()
    """Paths of those backups (``len(size_dropped) == dropped_by_size``)."""

    @property
    def kept_bytes(self) -> int:
        return sum(backup.size for backup in self.keep)


def _check_limit(value: object, name: str, upper: int) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int or None")
    if not 0 <= value <= upper:
        raise ValueError(f"{name} must be between 0 and {upper}")
    return int(value)


def _check_now(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError("now must be a number or None")
    try:
        result = float(value)
    except OverflowError:
        raise ValueError("now must be finite") from None
    if not math.isfinite(result):
        raise ValueError("now must be finite")
    return result


@dataclass(frozen=True)
class RetentionPolicy:
    """Keep the newest backups, thinned older ones, within ``max_total_bytes``.

    ``max_count`` is the number of newest backups that are always wanted; with
    ``keep_hourly`` and ``keep_daily`` at 0 (the defaults) nothing older is
    wanted.  ``keep_hourly`` additionally wants the newest backup of each of that
    many hours, ``keep_daily`` the newest backup of each of that many days, both
    counted back from the newest backup (but from at most
    :data:`CLOCK_SKEW_TOLERANCE` after ``now`` when :meth:`plan` is given the
    current time).  Hours are UTC hours; days start at midnight ``day_offset``
    seconds east of UTC (pass the local UTC offset to get local days).  ``None``
    disables ``max_count`` or ``max_total_bytes``.

    Backups are ordered by timestamp (ties broken by path, so the result never
    depends on input order).  Starting from the newest, wanted backups are kept
    while the size limit allows it; the first wanted backup that does not fit, and
    every older one, is deleted, so the size limit never leaves a gap in the kept
    history.  Backups that are not wanted are deleted.

    Paths passed as ``protect`` are never deleted.  They still count toward
    ``max_count`` and the size limit, so other backups make room for them.
    """

    max_count: int | None = 10
    max_total_bytes: int | None = 500 * 1024 * 1024
    keep_hourly: int = 0
    keep_daily: int = 0
    day_offset: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "max_count", _check_limit(self.max_count, "max_count", MAX_BACKUPS))
        object.__setattr__(
            self, "max_total_bytes", _check_limit(self.max_total_bytes, "max_total_bytes", MAX_BYTES)
        )
        for name in ("keep_hourly", "keep_daily"):
            value = _check_limit(getattr(self, name), name, MAX_TIER)
            if value is None:
                raise TypeError(f"{name} must be an int")
            object.__setattr__(self, name, value)
        offset = self.day_offset
        if isinstance(offset, bool) or not isinstance(offset, int):
            raise TypeError("day_offset must be an int")
        if not -MAX_DAY_OFFSET <= offset <= MAX_DAY_OFFSET:
            raise ValueError(f"day_offset must be between {-MAX_DAY_OFFSET} and {MAX_DAY_OFFSET} seconds")
        object.__setattr__(self, "day_offset", int(offset))

    def _wanted(self, newest_first: list[BackupInfo], protected: set[str], now: float | None) -> set[str]:
        wanted: set[str] = set()
        count = len(protected)
        for backup in newest_first:
            if backup.path in protected:
                continue
            if self.max_count is not None and count >= self.max_count:
                break
            wanted.add(backup.path)
            count += 1
        if not newest_first:
            return wanted
        reference = max(backup.timestamp for backup in newest_first)
        if now is not None:
            # A backup named far ahead (the clock was wrong) must not move the tiers.
            reference = min(reference, now + CLOCK_SKEW_TOLERANCE)
        for span, width, offset in ((self.keep_hourly, _HOUR, 0), (self.keep_daily, _DAY, self.day_offset)):
            if span <= 0:
                continue
            newest_bucket = math.floor((reference + offset) / width)
            seen: set[int] = set()
            for backup in newest_first:
                bucket = math.floor((backup.timestamp + offset) / width)
                if bucket > newest_bucket:
                    continue  # named after the reference: not part of the history it measures
                if newest_bucket - bucket >= span:
                    break  # newest first: every later backup is older still
                if bucket not in seen:
                    seen.add(bucket)
                    wanted.add(backup.path)
        return wanted

    def plan(
        self, backups: Iterable[BackupInfo], protect: Iterable[str] = (), *, now: float | None = None
    ) -> RetentionPlan:
        """Which of ``backups`` to keep and delete.  ``now`` is the current time
        (POSIX seconds); without it the tiers are measured from the newest backup
        however far ahead it is named."""
        current = _check_now(now)
        unique: dict[str, BackupInfo] = {}
        for count, backup in enumerate(backups):
            if count >= MAX_BACKUPS:
                raise ValueError(f"more than {MAX_BACKUPS} backups")
            if not isinstance(backup, BackupInfo):
                raise TypeError("backups must be BackupInfo objects")
            seen = unique.get(backup.path)
            # The same file listed twice is one backup; keep the newest description.
            if seen is None or (backup.timestamp, backup.size) > (seen.timestamp, seen.size):
                unique[backup.path] = backup
        if isinstance(protect, str):
            protect = (protect,)
        protected = {path for path in protect if isinstance(path, str)} & set(unique)
        newest_first = sorted(unique.values(), key=lambda b: (b.timestamp, b.path), reverse=True)
        ranked = newest_first
        if current is not None:
            # Backups named implausibly far ahead come after the real history, so
            # they never take its count slots or its share of the size limit.
            limit = current + CLOCK_SKEW_TOLERANCE
            ranked = [b for b in newest_first if b.timestamp <= limit] + [
                b for b in newest_first if b.timestamp > limit
            ]
        wanted = self._wanted(ranked, protected, current)
        total = sum(unique[path].size for path in protected)
        kept: set[str] = set(protected)
        full = False
        dropped: set[str] = set()
        for backup in ranked:
            if backup.path in protected:
                continue
            if backup.path in wanted:
                if not full and (self.max_total_bytes is None or total + backup.size <= self.max_total_bytes):
                    kept.add(backup.path)
                    total += backup.size
                    continue
                full = True
                dropped.add(backup.path)
        keep = [backup for backup in newest_first if backup.path in kept]
        delete = [backup for backup in reversed(newest_first) if backup.path not in kept]
        return RetentionPlan(
            keep=tuple(keep), delete=tuple(delete), dropped_by_size=len(dropped), size_dropped=frozenset(dropped)
        )

    def apply(
        self, backups: Iterable[BackupInfo], protect: Iterable[str] = (), *, now: float | None = None
    ) -> list[str]:
        """Paths of the backups to delete, oldest first (``now`` as for :meth:`plan`)."""
        return [backup.path for backup in self.plan(backups, protect, now=now).delete]
