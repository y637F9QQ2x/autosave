"""The autosave state machine, driven by an external clock.

::

    IDLE --(changes seen)--> WAITING --(due, analysis idle)--> SAVING
     ^                          |  ^                            |   |
     |   (changes gone) <-------+  +--(failed / postponed)------+   |
     |                                                              v
     +-----------------(backup finished)------------- BACKING_UP <--+ (saved)

* **Idle detection**: nothing happens while the file has no unsaved changes.  The
  first tick that sees changes schedules a save ``interval`` seconds later.  If the
  changes disappear before then (the user saved, or undid everything), the
  scheduler goes back to IDLE without saving.
* **Backoff while analysis runs**: a save that falls due while analysis is busy is
  postponed by ``busy_backoff`` seconds, doubling on every further postponement up
  to ``busy_backoff_max``.  Once a save has been overdue for ``max_defer`` seconds
  it happens even while analysis is running (``max_defer = 0`` waits forever).
* **Retry**: a failed save is retried after ``retry_delay`` seconds, doubling up to
  ``retry_delay_max`` while it keeps failing.
* **Manual requests** (``request_save``) start a save on the next tick, whether or
  not the file has changes and whether or not analysis is running.
* **Backup requests** (``request_backup``, for example after the user saved the
  file with File > Save) start a backup on the next tick without saving.  A
  pending save keeps its schedule: after the backup the scheduler returns to
  WAITING with the same due time.

The scheduler never issues a new action while a save or backup is in progress;
the caller reports completion with :meth:`AutosaveScheduler.save_finished`,
:meth:`~AutosaveScheduler.save_skipped` and :meth:`~AutosaveScheduler.backup_finished`.
Time is whatever monotonic clock the caller passes in; a clock that goes
backwards is treated as standing still.
"""

from __future__ import annotations

import enum
import math
from dataclasses import dataclass

from .errors import ConfigError, SchedulerError

__all__ = [
    "MAX_DEFER",
    "MAX_INTERVAL",
    "MIN_DELAY",
    "MIN_INTERVAL",
    "Action",
    "AutosaveScheduler",
    "SchedulerConfig",
    "State",
]

MIN_INTERVAL = 1.0
MAX_INTERVAL = 7 * 24 * 3600.0
MIN_DELAY = 0.1
MAX_DEFER = 30 * 24 * 3600.0
_MAX_DOUBLINGS = 60


class State(enum.Enum):
    IDLE = "idle"
    WAITING = "waiting"
    SAVING = "saving"
    BACKING_UP = "backing_up"


class Action(enum.Enum):
    NONE = "none"
    SAVE = "save"
    BACKUP = "backup"


def _number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a number")
    try:
        result = float(value)
    except OverflowError:
        raise ValueError(f"{name} must be finite") from None
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite")
    return result


@dataclass(frozen=True)
class SchedulerConfig:
    """Timing of the scheduler, in seconds."""

    interval: float = 300.0
    busy_backoff: float = 15.0
    busy_backoff_max: float = 120.0
    max_defer: float = 1800.0
    retry_delay: float = 30.0
    retry_delay_max: float = 600.0
    backups: bool = True

    def __post_init__(self) -> None:
        def field(name: str, low: float, high: float) -> float:
            value = _number(getattr(self, name), name)
            if not low <= value <= high:
                raise ConfigError(f"{name} must be between {low:g} and {high:g} seconds")
            object.__setattr__(self, name, value)
            return value

        field("interval", MIN_INTERVAL, MAX_INTERVAL)
        backoff = field("busy_backoff", MIN_DELAY, MAX_INTERVAL)
        field("busy_backoff_max", backoff, MAX_INTERVAL)
        field("max_defer", 0.0, MAX_DEFER)
        retry = field("retry_delay", MIN_DELAY, MAX_INTERVAL)
        field("retry_delay_max", retry, MAX_INTERVAL)
        if not isinstance(self.backups, bool):
            raise TypeError("backups must be a bool")


def _backoff(base: float, cap: float, step: int) -> float:
    return min(cap, base * 2.0 ** min(step, _MAX_DOUBLINGS))


class AutosaveScheduler:
    """Decides when to save and back up one file.  Not thread-safe."""

    def __init__(self, config: SchedulerConfig | None = None) -> None:
        if config is None:
            config = SchedulerConfig()
        if not isinstance(config, SchedulerConfig):
            raise TypeError("config must be a SchedulerConfig")
        self._config = config
        self._state = State.IDLE
        self._now: float | None = None
        self._cycle_start: float | None = None
        self._due: float | None = None
        self._overdue_since: float | None = None
        self._deferrals = 0
        self._failures = 0
        self._requested = False
        self._backup_requested = False
        self._manual = False
        self._last_save: float | None = None
        self._saves = 0
        self._total_failures = 0
        self._skips = 0
        self._backups = 0
        self._backup_failures = 0

    # ------------------------------------------------------------ properties

    @property
    def config(self) -> SchedulerConfig:
        return self._config

    @property
    def state(self) -> State:
        return self._state

    @property
    def due(self) -> float | None:
        """When the next save attempt is due (WAITING only)."""
        return self._due if self._state is State.WAITING else None

    @property
    def cycle_start(self) -> float | None:
        """When the unsaved changes of the current cycle were first seen."""
        return self._cycle_start

    @property
    def deferrals(self) -> int:
        """Postponements of the pending save (analysis running or save skipped)."""
        return self._deferrals

    @property
    def consecutive_failures(self) -> int:
        return self._failures

    @property
    def total_failures(self) -> int:
        return self._total_failures

    @property
    def saves(self) -> int:
        return self._saves

    @property
    def skips(self) -> int:
        return self._skips

    @property
    def backups(self) -> int:
        return self._backups

    @property
    def backup_failures(self) -> int:
        return self._backup_failures

    @property
    def last_save(self) -> float | None:
        return self._last_save

    @property
    def requested(self) -> bool:
        return self._requested

    @property
    def backup_requested(self) -> bool:
        return self._backup_requested

    @property
    def manual(self) -> bool:
        """Whether the save in progress (or the last one) was requested manually."""
        return self._manual

    @property
    def now(self) -> float | None:
        """The latest time seen."""
        return self._now

    def seconds_until_due(self, now: float) -> float | None:
        # Read each field once: another thread may move the cycle on (setting
        # ``_due`` to None) between two reads.
        state, due = self._state, self._due
        if state is not State.WAITING or due is None:
            return None
        return max(0.0, due - _number(now, "now"))

    # --------------------------------------------------------------- control

    def request_save(self) -> None:
        """Save on the next tick (after the operation in progress, if any)."""
        self._requested = True

    def cancel_request(self) -> None:
        self._requested = False

    def request_backup(self) -> None:
        """Back up on the next tick (after the operation in progress, if any)."""
        self._backup_requested = True

    def reconfigure(self, config: SchedulerConfig) -> None:
        """Use new timing.  A pending, not yet postponed save is rescheduled."""
        if not isinstance(config, SchedulerConfig):
            raise TypeError("config must be a SchedulerConfig")
        self._config = config
        if (
            self._state is State.WAITING
            and self._failures == 0
            and self._deferrals == 0
            and self._cycle_start is not None
        ):
            self._due = self._cycle_start + config.interval

    def tick(self, now: float, is_modified: bool, is_busy: bool) -> Action:
        """Advance to ``now``; return what the caller should do next."""
        now = self._advance(now)
        if self._state in (State.SAVING, State.BACKING_UP):
            return Action.NONE
        if self._requested:
            return self._begin_save(manual=True)
        if self._backup_requested:
            self._backup_requested = False
            self._state = State.BACKING_UP
            return Action.BACKUP
        modified = bool(is_modified)
        if self._state is State.IDLE:
            if modified:
                self._state = State.WAITING
                self._cycle_start = now
                self._due = now + self._config.interval
            return Action.NONE
        # WAITING
        if not modified:
            self._reset_cycle()
            self._state = State.IDLE
            return Action.NONE
        due = self._due if self._due is not None else now
        if now < due:
            return Action.NONE
        if bool(is_busy):
            if self._overdue_since is None:
                self._overdue_since = due
            limit = self._config.max_defer
            if limit > 0 and now - self._overdue_since >= limit:
                return self._begin_save(manual=False)
            next_due = now + _backoff(
                self._config.busy_backoff, self._config.busy_backoff_max, self._deferrals
            )
            if limit > 0:
                next_due = min(next_due, self._overdue_since + limit)
            self._deferrals += 1
            self._due = next_due
            return Action.NONE
        return self._begin_save(manual=False)

    def save_finished(self, now: float, success: bool) -> Action:
        """Report the outcome of a save; returns ``BACKUP`` when a backup is due."""
        self._expect(State.SAVING, "save_finished")
        now = self._advance(now)
        if success:
            self._saves += 1
            self._failures = 0
            self._last_save = now
            self._reset_cycle()
            if self._config.backups:
                self._state = State.BACKING_UP
                return Action.BACKUP
            self._state = State.IDLE
            return Action.NONE
        self._failures += 1
        self._total_failures += 1
        self._state = State.WAITING
        if self._cycle_start is None:
            self._cycle_start = now
        self._due = now + _backoff(self._config.retry_delay, self._config.retry_delay_max, self._failures - 1)
        self._overdue_since = None
        self._deferrals = 0
        return Action.NONE

    def save_skipped(self, now: float) -> Action:
        """The save did not run (for example a dialog was open); try again later."""
        self._expect(State.SAVING, "save_skipped")
        now = self._advance(now)
        self._skips += 1
        self._state = State.WAITING
        if self._cycle_start is None:
            self._cycle_start = now
        self._due = now + _backoff(self._config.busy_backoff, self._config.busy_backoff_max, self._deferrals)
        self._deferrals += 1
        return Action.NONE

    def backup_finished(self, now: float, success: bool) -> Action:
        """Report the outcome of a backup; the scheduler returns to IDLE (or to
        WAITING when the backup interrupted a pending save)."""
        self._expect(State.BACKING_UP, "backup_finished")
        self._advance(now)
        if success:
            self._backups += 1
        else:
            self._backup_failures += 1
        self._state = State.IDLE if self._cycle_start is None else State.WAITING
        return Action.NONE

    def abandon(self, now: float) -> Action:
        """Treat the operation in progress, if any, as failed."""
        if self._state is State.SAVING:
            return self.save_finished(now, False)
        if self._state is State.BACKING_UP:
            return self.backup_finished(now, False)
        self._advance(now)
        return Action.NONE

    # --------------------------------------------------------------- helpers

    def _advance(self, now: object) -> float:
        value = _number(now, "now")
        if self._now is not None and value < self._now:
            value = self._now
        self._now = value
        return value

    def _expect(self, state: State, method: str) -> None:
        if self._state is not state:
            raise SchedulerError(f"{method}() called in state {self._state.value}")

    def _begin_save(self, *, manual: bool) -> Action:
        self._state = State.SAVING
        self._requested = False
        if self._config.backups:
            self._backup_requested = False  # the backup after this save covers it
        self._manual = manual
        return Action.SAVE

    def _reset_cycle(self) -> None:
        self._cycle_start = None
        self._due = None
        self._overdue_since = None
        self._deferrals = 0
