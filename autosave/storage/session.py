"""One autosaved file: watches its state, saves it and keeps rolling backups.

The Binary Ninja specifics live behind :class:`ViewOps` (implemented by the
adapter), so everything here runs and is tested without Binary Ninja.

Threading: :meth:`AutosaveSession.poll` and :meth:`~AutosaveSession.perform` run
on one worker thread.  :meth:`~AutosaveSession.request_save`,
:meth:`~AutosaveSession.request_backup`, :meth:`~AutosaveSession.stop`,
:meth:`~AutosaveSession.suspend`, :meth:`~AutosaveSession.resume`,
:attr:`~AutosaveSession.held`, :attr:`~AutosaveSession.status` and
:meth:`~AutosaveSession.inventory` may be used from any thread; they never block.

Backups are made

* after every successful autosave or **Save and Back Up Now**,
* once before the first autosave of a session (the *baseline*: the database as it
  was before Autosave first wrote to it), unless a backup made after the
  database's last change already exists, and
* after the database was saved outside Autosave (File > Save, a script): the
  adapter reports such saves through :meth:`~AutosaveSession.request_backup`,
  and as a fallback a change of the database file's size or modification time
  that Autosave did not cause triggers a backup once the file is stable.
"""

from __future__ import annotations

import enum
import os
import threading
import time
from dataclasses import dataclass, replace
from typing import Callable, Protocol

from ..core.config import MIB, AutosaveConfig
from ..core.errors import AutosaveError, BackupCancelled, InsufficientSpace, RotationError, SchedulerError, VerificationError
from ..core.layout import DATABASE_EXTENSION, ProjectLocation, backup_dir_for, new_database_path
from ..core.report import format_time
from ..core.retention import CLOCK_SKEW_TOLERANCE
from ..core.scheduler import Action, AutosaveScheduler, State
from ..core.status import AUTO, USER, BackupSummary, SessionStatus, summarize_backups
from .header_check import verify_copy
from .live_file import LiveFiles
from .rotation import (
    PruneResult,
    database_footprint,
    discard_backup,
    list_backups,
    prune_backups,
    remove_stale_temp_files,
    rotate_backup,
)
from .sqlite_backup import verify_backup

__all__ = [
    "AUTO",
    "Signature",
    "CLOSING",
    "MIN_FREE_BYTES",
    "NO_PROGRESS",
    "PROBE_FAILURE_LIMIT",
    "USER",
    "AutosaveSession",
    "BackupLocation",
    "BackupSummary",
    "Progress",
    "SaveResult",
    "SessionEvent",
    "SessionStatus",
    "ViewOps",
    "ViewStatus",
    "backup_location",
    "describe_error",
    "reason_notice",
    "summarize_backups",
]

CLOSING = "closing"
"""Suspension reason used while the UI closes a file."""
PROBE_FAILURE_LIMIT = 3
"""Consecutive failures to read a view's state after which its session ends."""
MAX_MESSAGE_LENGTH = 500
MAX_REPORTED_PRUNE_FAILURES = 5
MIN_FREE_BYTES = 64 * MIB
"""Free space that must remain on the backup drive after a copy (at least; the
database's own size is reserved when it is larger), so a backup never takes the
space Binary Ninja needs for its next save."""


class SaveResult(enum.Enum):
    SAVED = "saved"
    FAILED = "failed"
    SKIPPED = "skipped"
    """The save did not run because the guard said no or a dialog was open."""


@dataclass(frozen=True)
class ViewStatus:
    """What the adapter reports about a view on every poll."""

    closed: bool = False
    modified: bool = False
    busy: bool = False
    database_path: str | None = None
    """Path of the database backing the view, ``None`` when it has none."""
    original_path: str | None = None
    """Path of the analysed file (used to name a new database)."""
    name: str = ""
    can_create_database: bool = True
    """``False`` when Autosave must not create a database next to the file."""
    backup_name: str | None = None
    """File name the backups are named after (default: the database's file name)."""
    project: ProjectLocation | None = None
    """Set for databases that belong to a Binary Ninja project."""


@dataclass(frozen=True)
class SessionEvent:
    level: str
    """``"debug"``, ``"info"``, ``"warn"`` or ``"error"``."""
    kind: str
    message: str


@dataclass(frozen=True)
class BackupLocation:
    """Where the backups of a database go, and the name they are named after."""

    database_path: str
    directory: str
    name: str


class Progress(Protocol):
    """How a running save or backup reports progress and learns of cancellation."""

    def report(self, text: str) -> None: ...

    @property
    def cancelled(self) -> bool: ...


class _NoProgress:
    __slots__ = ()  # no instance state: one shared instance is enough
    cancelled = False

    def report(self, text: str) -> None:
        pass


NO_PROGRESS: Progress = _NoProgress()


class ViewOps(Protocol):
    """Operations on one view.  ``guard`` must be checked right before saving.

    ``trim_snapshots`` asks Binary Ninja to trim the database's snapshot history
    while saving; ``progress(done, total)`` is called while the save runs.
    """

    def probe(self) -> ViewStatus: ...

    def save(
        self, guard: Callable[[], bool], *, trim_snapshots: bool = False, progress: Callable[[int, int], bool] | None = None
    ) -> SaveResult: ...

    def create_database(
        self,
        path: str,
        guard: Callable[[], bool],
        *,
        trim_snapshots: bool = False,
        progress: Callable[[int, int], bool] | None = None,
    ) -> SaveResult: ...


def describe_error(exc: BaseException) -> str:
    """A short, single-line description of an exception."""
    if isinstance(exc, OSError) and exc.strerror:
        text = exc.strerror if exc.filename is None else f"{exc.strerror}: {exc.filename}"
    else:
        text = str(exc) or type(exc).__name__
    text = " ".join(text.split())
    if len(text) > MAX_MESSAGE_LENGTH:
        text = text[: MAX_MESSAGE_LENGTH - 3] + "..."
    return text


def _mib(size: int) -> str:
    return f"{size / MIB:.1f} MiB"


Signature = tuple[int, int, int, int]


def _file_signature(path: str) -> Signature | None:
    """Size and modification time of a database file and of its write-ahead log.

    In WAL mode a save may only append to ``<db>-wal`` and leave the main file
    untouched until SQLite checkpoints it, so both are watched.
    """
    try:
        info = os.stat(path)
    except (OSError, ValueError):
        return None
    try:
        wal = os.stat(path + "-wal")
        log = (wal.st_size, wal.st_mtime_ns)
    except (OSError, ValueError):
        log = (-1, -1)
    return (info.st_size, info.st_mtime_ns) + log


def _local_offset(timestamp: float) -> int:
    """Seconds east of UTC of the local time zone at ``timestamp`` (0 when unknown)."""
    try:
        offset = int(time.localtime(timestamp).tm_gmtoff or 0)
    except (OverflowError, OSError, ValueError, TypeError, AttributeError):
        return 0
    return max(-86_400, min(86_400, offset))


def _percent(done: int, total: int) -> str:
    if total <= 0:
        return ""
    return f" ({max(0, min(100, done * 100 // total))}%)"


def backup_location(
    database_path: str | None,
    config: AutosaveConfig,
    *,
    backup_name: str | None = None,
    project: ProjectLocation | None = None,
) -> BackupLocation | None:
    """Where the backups of ``database_path`` go under ``config`` (``None``: unusable path)."""
    if not database_path:
        return None
    try:
        directory = backup_dir_for(database_path, config.backup_directory, project)
        name = backup_name or os.path.basename(os.path.abspath(database_path))
    except (TypeError, ValueError):
        return None
    if not name:
        return None
    return BackupLocation(database_path=database_path, directory=directory, name=name)


class AutosaveSession:
    """Autosave state of one file."""

    def __init__(
        self,
        ops: ViewOps,
        config: AutosaveConfig,
        *,
        name: str = "",
        automatic: bool = True,
        origin: str = USER,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        path_exists: Callable[[str], bool] = os.path.lexists,
        utc_offset: Callable[[float], int] = _local_offset,
        baseline: str | None = None,
    ) -> None:
        if not isinstance(config, AutosaveConfig):
            raise TypeError("config must be an AutosaveConfig")
        if origin not in (AUTO, USER):
            raise ValueError("origin must be AUTO or USER")
        self._ops = ops
        self._config = config
        self._scheduler = AutosaveScheduler(config.scheduler_config())
        self._name = str(name) or "untitled"
        self._automatic = bool(automatic)
        self._origin = origin
        self._clock = clock
        self._wall_clock = wall_clock
        self._path_exists = path_exists
        self._utc_offset = utc_offset
        self._stopped = threading.Event()
        self._request = threading.Event()
        self._backup_request = threading.Event()
        self._suspension: tuple[str, float] | None = None
        self._held = False
        self._closed = False
        self._served = False
        self._probe_failures = 0
        self._notices: set[str] = set()
        self._target: tuple[str, str] | None = None
        self._view: ViewStatus | None = None
        self._database_path: str | None = None
        self._backup_name: str | None = None
        self._project: ProjectLocation | None = None
        self._last_save: float | None = None
        self._last_backup: str | None = None
        self._last_backup_time: float | None = None
        self._last_error: str | None = None
        self._backups = 0
        self._backup_failures = 0
        self._size_limited = 0
        self._backup_state: tuple[str, str] | None = None
        # ``baseline``: the as-opened backup an earlier session of the same open
        # file made (or found). It stays the baseline (protected from pruning)
        # when the first save finds it among this file's backups.
        self._baseline: str | None = str(baseline) if baseline else None
        self._baseline_checked = False
        self._external_pending = False
        self._signature_path: str | None = None
        self._recorded_signature: Signature | None = None
        self._candidate_signature: Signature | None = None
        self._covered_signature: Signature | None = None
        """The database state the last save or backup of this session reflects."""
        self._progress: Progress = NO_PROGRESS
        self._live = LiveFiles()
        """How the open database is read (see :mod:`.live_file`); closed when the session ends."""
        self._notifications: list[tuple[str, str]] = []
        self._notifications_lock = threading.Lock()
        self.view_config: tuple[AutosaveConfig, int] | None = None
        """Per-file configuration cached by the service (config, generation)."""
        self._status = self._snapshot()

    # ----------------------------------------------------- any-thread control

    @property
    def name(self) -> str:
        return self._name

    @property
    def ops(self) -> ViewOps:
        return self._ops

    @property
    def baseline(self) -> str | None:
        """The backup of the database as it was before the first autosave, if known."""
        return self._baseline

    @property
    def automatic(self) -> bool:
        return self._automatic

    @automatic.setter
    def automatic(self, value: bool) -> None:
        self._automatic = bool(value)
        self._refresh()

    @property
    def origin(self) -> str:
        """:data:`AUTO` (Start Automatically) or :data:`USER` (Enable for This File)."""
        return self._origin

    @origin.setter
    def origin(self, value: str) -> None:
        if value not in (AUTO, USER):
            raise ValueError("origin must be AUTO or USER")
        self._origin = value
        self._refresh()

    @property
    def held(self) -> bool:
        """Paused by the user (Pause All Files): nothing is saved or backed up,
        except what the user asks for explicitly."""
        return self._held

    @held.setter
    def held(self, value: bool) -> None:
        self._held = bool(value)
        self._refresh()

    @property
    def config(self) -> AutosaveConfig:
        return self._config

    @property
    def stopped(self) -> bool:
        return self._stopped.is_set()

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def suspension(self) -> tuple[str, float] | None:
        """``(reason, since)`` while suspended, else ``None``."""
        return self._suspension

    @property
    def finished(self) -> bool:
        """True once the session has nothing left to do and can be dropped."""
        if self._stopped.is_set() or self._closed:
            return True
        if self._automatic or self._request.is_set() or self._backup_request.is_set() or not self._served:
            return False
        return self._scheduler.state in (State.IDLE, State.WAITING)

    @property
    def status(self) -> SessionStatus:
        return self._status

    @property
    def scheduler(self) -> AutosaveScheduler:
        """The underlying state machine (for inspection; worker thread only)."""
        return self._scheduler

    def request_save(self) -> None:
        self._request.set()

    def request_backup(self) -> None:
        """Back up on the next poll (the database was saved outside Autosave)."""
        self._backup_request.set()

    def stop(self) -> None:
        self._stopped.set()
        self.release_files()
        self._refresh()

    def release_files(self) -> None:
        """Close the descriptors kept on the database (once a running backup is done).

        Called when the session ends; later backups of this session fail."""
        self._live.close()

    def suspend(self, reason: str, since: float) -> None:
        self._suspension = (str(reason), float(since))
        self._refresh()

    def resume(self) -> None:
        self._suspension = None
        self._refresh()

    def may_save(self) -> bool:
        """The guard: saving is allowed only while running and not suspended (and,
        while paused, only for a save the user asked for)."""
        if self._stopped.is_set() or self._suspension is not None:
            return False
        return not self._held or (self._scheduler.state is State.SAVING and self._scheduler.manual)

    def take_notifications(self) -> list[tuple[str, str]]:
        """``(level, message)`` outcomes of saves the user asked for, to show them."""
        with self._notifications_lock:
            found, self._notifications = self._notifications, []
        return found

    def location(self) -> BackupLocation | None:
        """Where this file's backups go (``None`` until a database is known)."""
        return backup_location(self._database_path, self._config, backup_name=self._backup_name, project=self._project)

    def inventory(self) -> BackupSummary | None:
        """The backups of this file's database on disk (``None`` when unknown)."""
        location = self.location()
        if location is None:
            return None
        try:
            return summarize_backups(list_backups(location.directory, location.name, self._config.naming))
        except (RotationError, TypeError, ValueError):
            return None

    # --------------------------------------------------------- worker thread

    def update_config(self, config: AutosaveConfig) -> None:
        if not isinstance(config, AutosaveConfig):
            raise TypeError("config must be an AutosaveConfig")
        if config == self._config:
            return
        self._config = config
        self._scheduler.reconfigure(config.scheduler_config())
        self._notices.clear()
        self._refresh()

    def poll(self) -> tuple[Action, list[SessionEvent]]:
        """Read the view's state and advance the scheduler (cheap)."""
        events: list[SessionEvent] = []
        if self._stopped.is_set() or self._closed or self._suspension is not None:
            self._refresh()
            return Action.NONE, events
        if self._held and not self._request.is_set():
            self._refresh()
            return Action.NONE, events
        now = self._clock()
        try:
            view = self._ops.probe()
            if not isinstance(view, ViewStatus):
                raise TypeError("probe() did not return a ViewStatus")
        except Exception as exc:
            self._probe_failures += 1
            if self._probe_failures >= PROBE_FAILURE_LIMIT:
                self._closed = True
                self.release_files()
                events.append(
                    SessionEvent(
                        "error",
                        "probe_failed",
                        f"Autosave stopped for {self._name}: its state cannot be read ({describe_error(exc)}).",
                    )
                )
            self._refresh()
            return Action.NONE, events
        self._probe_failures = 0
        self._view = view
        if view.name:
            self._name = view.name
        if view.closed:
            self._closed = True
            self.release_files()
            events.append(SessionEvent("debug", "closed", f"Autosave stopped for {self._name}: the file was closed."))
            self._refresh()
            return Action.NONE, events
        requested = self._request.is_set()
        if requested:
            self._request.clear()
        backup_requested = self._backup_request.is_set()
        if backup_requested:
            self._backup_request.clear()
        target, reason = self._choose_target(view)
        self._target = target
        if target is None:
            existing = None
            if reason == "database_exists" and view.original_path:
                existing = view.original_path + DATABASE_EXTENSION
            kind, level, text = reason_notice(reason or "no_database", self._name, existing)
            if requested:
                self._served = True
                events.append(SessionEvent("warn", "manual_refused", text))
                self._notify("warn", text)
            elif self._automatic and view.modified:
                self._notice(events, kind, level, text)
            self._refresh()
            return Action.NONE, events
        changed = target[0] == "save" and self._automatic and self._database_changed(target[1])
        if backup_requested and target[0] == "save" and self._already_covered(target[1]):
            backup_requested = False  # the notification was for a state already backed up
        if (backup_requested or changed) and self._config.backups_enabled and target[0] == "save":
            self._external_pending = True
            self._scheduler.request_backup()
        if requested:
            self._scheduler.request_save()
        deferrals = self._scheduler.deferrals
        action = self._scheduler.tick(now, view.modified if self._automatic else False, view.busy)
        if action is Action.NONE and deferrals == 0 and self._scheduler.deferrals > 0 and view.busy:
            events.append(
                SessionEvent("info", "deferred", f"Autosave postponed saving {self._name} while analysis is running.")
            )
        self._refresh()
        return action, events

    def perform(self, action: Action, progress: Progress | None = None) -> list[SessionEvent]:
        """Carry out ``action`` returned by :meth:`poll` (slow: saves and copies).

        ``progress`` receives status texts and can cancel the backup part.
        """
        events: list[SessionEvent] = []
        if action is Action.NONE:
            return events
        expected = State.SAVING if action is Action.SAVE else State.BACKING_UP
        if self._scheduler.state is not expected:
            raise SchedulerError(f"cannot perform {action.value} in state {self._scheduler.state.value}")
        self._progress = progress if progress is not None else NO_PROGRESS
        try:
            with self._live.hold():  # stopping meanwhile closes the database's descriptors afterwards
                if action is Action.SAVE:
                    self._perform_save(events)
                else:
                    purpose = "external" if self._external_pending else "save"
                    self._external_pending = False
                    self._perform_backup(events, self._database_path, purpose)
        finally:
            self._progress = NO_PROGRESS
            self.abandon_if_stuck()
            if not self._automatic:
                self._served = True
            self._refresh()
        return events

    def abandon_if_stuck(self) -> None:
        """Mark an interrupted save or backup as failed so the machine moves on."""
        if self._scheduler.state in (State.SAVING, State.BACKING_UP):
            if self._scheduler.state is State.BACKING_UP:
                self._backup_failures += 1
            self._scheduler.abandon(self._clock())
            self._refresh()

    # --------------------------------------------------------------- helpers

    def _notice(self, events: list[SessionEvent], kind: str, level: str, message: str) -> None:
        if kind in self._notices:
            return
        self._notices.add(kind)
        events.append(SessionEvent(level, kind, message))

    def _notify(self, level: str, message: str) -> None:
        with self._notifications_lock:
            self._notifications.append((level, message))

    def _choose_target(self, view: ViewStatus) -> tuple[tuple[str, str] | None, str | None]:
        if view.database_path:
            self._database_path = view.database_path
            self._backup_name = view.backup_name
            self._project = view.project
            for kind in ("no_database", "cannot_create", "database_exists"):
                self._notices.discard(kind)
            return ("save", view.database_path), None
        if not self._config.create_database:
            return None, "no_database"
        if not view.can_create_database or not view.original_path:
            return None, "cannot_create"
        candidate = new_database_path(view.original_path, self._path_exists)
        if candidate is None:
            return None, "database_exists"
        return ("create", candidate), None

    def _database_changed(self, path: str) -> bool:
        """Whether the database file changed without Autosave and has settled since.

        The first sight of a file only records it.  A change is acted on once the
        same new size and modification time are seen on two polls in a row, so a
        save that is still being written is not copied halfway.
        """
        signature = _file_signature(path)
        if signature is None:
            return False
        if path != self._signature_path or self._recorded_signature is None:
            self._signature_path = path
            self._recorded_signature = signature
            self._candidate_signature = None
            return False
        if signature == self._recorded_signature:
            self._candidate_signature = None
            return False
        if signature != self._candidate_signature:
            self._candidate_signature = signature
            return False
        self._recorded_signature = signature
        self._candidate_signature = None
        return True

    def _record_signature(self, path: str | None) -> None:
        """Autosave itself saved or backed up ``path``: this state needs no backup."""
        if not path:
            return
        self._signature_path = path
        self._recorded_signature = _file_signature(path)
        self._covered_signature = self._recorded_signature
        self._candidate_signature = None

    def _already_covered(self, path: str) -> bool:
        signature = _file_signature(path)
        return signature is not None and path == self._signature_path and signature == self._covered_signature

    def _save_progress(self, verb: str) -> Callable[[int, int], bool]:
        def progress(done: int, total: int) -> bool:
            try:
                self._progress.report(f"Autosave: {verb} {self._name}{_percent(int(done), int(total))}")
            except Exception:  # progress display must never break a save
                pass
            return True

        return progress

    def _copy_progress(self) -> Callable[[int, int], bool]:
        def progress(done: int, total: int) -> bool:
            try:
                self._progress.report(f"Autosave: backing up {self._name}{_percent(done, total)}")
            except Exception:
                pass
            return not self._progress.cancelled

        return progress

    def _perform_save(self, events: list[SessionEvent]) -> None:
        target = self._target
        manual = self._scheduler.manual
        error: str | None = None
        result = SaveResult.FAILED
        refused = False
        if target is None:
            error = "nothing to save to"
        else:
            kind, path = target
            if kind == "save" and not self._baseline_checked:
                self._baseline_checked = True
                if self._config.backups_enabled and self._config.baseline_backup:
                    self._baseline_backup(events, path)
            options = {"trim_snapshots": self._config.trim_snapshots}
            try:
                if kind == "save":
                    outcome = self._ops.save(self.may_save, progress=self._save_progress("saving"), **options)
                else:
                    outcome = self._ops.create_database(
                        path, self.may_save, progress=self._save_progress("creating a database for"), **options
                    )
                if isinstance(outcome, SaveResult):
                    result = outcome
                else:
                    result = SaveResult.SAVED if outcome is True else SaveResult.FAILED
            except FileExistsError:
                refused = True
            except Exception as exc:
                error = describe_error(exc)
        now = self._clock()
        if refused:
            assert target is not None
            self._scheduler.save_finished(now, False)
            _, _, text = reason_notice("database_exists", self._name, target[1])
            self._notices.add("database_exists")
            self._last_error = "Not saved: the database file already exists"
            events.append(SessionEvent("warn", "database_exists", text))
            if manual:
                self._notify("warn", text)
            return
        if result is SaveResult.SKIPPED:
            self._scheduler.save_skipped(now)
            if manual and not self._stopped.is_set() and self._suspension is None:
                self._request.set()  # a manual request is retried on the next poll
            events.append(
                SessionEvent("debug", "skipped", f"Autosave postponed saving {self._name} (a dialog is open or the file is closing).")
            )
            return
        if result is SaveResult.FAILED:
            self._scheduler.save_finished(now, False)
            detail = f": {error}" if error else ""
            self._last_error = f"Saving failed{detail}"
            retry = self._scheduler.seconds_until_due(now)
            when = f" Retrying in {retry:.0f} s." if retry is not None and self._automatic else ""
            events.append(SessionEvent("error", "save_failed", f"Autosave could not save {self._name}{detail}.{when}"))
            if manual:
                self._notify("error", f"Autosave could not save {self._name}{detail}.")
            return
        assert target is not None
        kind, path = target
        self._last_save = self._wall_clock()
        self._last_error = None
        if kind == "create":
            self._database_path = path
            done = f"created the database {path} for {self._name}"
            events.append(SessionEvent("info", "created", f"Autosave created the database {path} for {self._name}."))
        else:
            done = f"saved {self._name}"
            events.append(SessionEvent("info", "saved", f"Autosave saved {self._name}."))
        self._record_signature(self._database_path)
        if self._scheduler.save_finished(now, True) is Action.BACKUP:
            self._external_pending = False  # this backup covers any outside save too
            outcome_kind, detail_text = self._perform_backup(events, self._database_path, "save")
        else:
            outcome_kind, detail_text = "off", None
        if manual:
            self._notify(*_manual_summary(done, outcome_kind, detail_text))

    def _perform_backup(self, events: list[SessionEvent], database_path: str | None, purpose: str) -> tuple[str, str | None]:
        """Back up in state BACKING_UP; returns ``(outcome, detail)`` for summaries."""
        config = self._config
        outcome = False
        result: tuple[str, str | None] = ("failed", None)
        try:
            if not config.backups_enabled:
                outcome = True
                result = ("off", None)
                return result
            if self._progress.cancelled:
                raise BackupCancelled("the backup was cancelled")
            if not database_path:
                raise AutosaveError("the database path is unknown")
            result = self._make_backup(events, database_path, purpose)
            outcome = True
        except BackupCancelled:
            self._backup_state = ("cancelled", "The last backup was cancelled.")
            events.append(SessionEvent("info", "backup_cancelled", f"Autosave skipped backing up {self._name}: cancelled."))
            outcome = True
            result = ("cancelled", None)
        except (AutosaveError, OSError, ValueError, TypeError) as exc:
            detail = describe_error(exc)
            self._fail_backup(events, detail)
            result = ("failed", detail)
        except Exception as exc:  # never let a backup problem stop autosaving
            detail = f"unexpected {type(exc).__name__}: {describe_error(exc)}"
            self._fail_backup(events, detail)
            result = ("failed", detail)
        finally:
            if self._scheduler.state is State.BACKING_UP:
                self._scheduler.backup_finished(self._clock(), outcome)
        return result

    def _make_backup(self, events: list[SessionEvent], database_path: str, purpose: str) -> tuple[str, str | None]:
        """Copy, verify and prune; ``("ok", path)`` or ``("skipped", why)``.  Raises on failure."""
        config = self._config
        location = backup_location(database_path, config, backup_name=self._backup_name, project=self._project)
        if location is None:
            raise AutosaveError(f"{database_path} is not a usable path")
        try:
            # With its write-ahead log: the log is copied too (or its pages end up in the copy).
            size = database_footprint(database_path)[0]
        except OSError as exc:
            raise AutosaveError(f"cannot read {database_path} ({describe_error(exc)})") from exc
        limit = config.max_backup_bytes
        if limit is not None and size > limit:
            note = f"the database ({_mib(size)}) is larger than the backup size limit ({_mib(limit)})"
            self._backup_state = ("too_large", f"No backups are made: {note}.")
            self._notice(events, "too_large", "warn", f"Autosave made no backup of {self._name}: {note}.")
            return ("skipped", note)
        now = self._wall_clock()
        self._record_signature(database_path)
        thorough = config.thorough_check

        def verify(copy: str) -> str | None:
            try:
                self._progress.report(f"Autosave: checking the backup of {self._name}")
            except Exception:
                pass
            return verify_backup(
                database_path, copy, thorough=thorough, live=self._live, cancelled=lambda: self._progress.cancelled
            )

        try:
            path = rotate_backup(
                database_path,
                location.directory,
                config.naming,
                now=now,
                name=location.name,
                verify=verify,
                progress=self._copy_progress(),
                min_free=max(MIN_FREE_BYTES, size),
                live=self._live,
            )
        except InsufficientSpace as exc:
            note = describe_error(exc)
            self._backup_state = ("no_space", f"No backup was made: {note}.")
            self._notice(events, "no_space", "warn", f"Autosave made no backup of {self._name}: {note}.")
            return ("skipped", note)
        except VerificationError as exc:
            raise AutosaveError(
                f"the copy failed its integrity check ({describe_error(exc)}) and was deleted; "
                "the older backups were kept"
            ) from exc
        problem = verify_copy(database_path, path, live=self._live)  # cheap re-check of the renamed file
        if problem is not None:
            discard_backup(path, location.directory, location.name, config.naming)  # the copy just written
            raise AutosaveError(f"the copy was not a complete database ({problem}) and was deleted")
        self._last_backup = path
        self._last_backup_time = now
        self._backups += 1
        self._backup_state = None
        self._notices.discard("too_large")
        self._notices.discard("no_space")
        if purpose == "baseline":
            self._baseline = path
            events.append(
                SessionEvent("info", "baseline", f"Autosave backed up {self._name} before its first autosave: {path}.")
            )
        elif purpose == "external":
            events.append(
                SessionEvent("info", "backed_up", f"Autosave backed up {self._name} to {path} (it was saved outside Autosave).")
            )
        else:
            events.append(SessionEvent("info", "backed_up", f"Autosave backed up {self._name} to {path}."))
        # The backup is complete from here on: housekeeping problems are only warnings.
        self._prune(events, location, path, now)
        return ("ok", path)

    def _baseline_backup(self, events: list[SessionEvent], database_path: str) -> None:
        """Back up the database as it is before Autosave first writes to it."""
        config = self._config
        try:
            # An as-opened backup inherited from an earlier session of this open
            # file that is gone is no longer the baseline (nor reported as one).
            if self._baseline is not None and not self._path_exists(self._baseline):
                self._baseline = None
            location = backup_location(database_path, config, backup_name=self._backup_name, project=self._project)
            if location is None:
                raise AutosaveError(f"{database_path} is not a usable path")
            try:
                # In WAL mode a save may only change the write-ahead log.
                changed_at = database_footprint(database_path)[1]
            except OSError as exc:
                raise AutosaveError(f"cannot read {database_path} ({describe_error(exc)})") from exc
            try:
                existing = list_backups(location.directory, location.name, config.naming)
            except RotationError:
                existing = None
            # The inherited baseline stays the baseline (protected from pruning) when
            # it is one of this file's backups (or the folder cannot be listed).
            inherited = self._baseline is not None and (
                existing is None or any(backup.path == self._baseline for backup in existing)
            )
            if not inherited:
                self._baseline = None
            # A backup named far in the future (made while the clock was wrong) says
            # nothing about when it was made: only plausible names count.
            latest = self._wall_clock() + CLOCK_SKEW_TOLERANCE
            plausible = [backup for backup in existing or () if backup.timestamp <= latest]
            if plausible and plausible[-1].timestamp >= changed_at:
                if not inherited:
                    self._baseline = plausible[-1].path  # already backed up since its last change
                return
            if self._progress.cancelled:
                raise BackupCancelled("the backup was cancelled")
            # The database changed since its newest backup (it may have been saved
            # while Autosave was off for it): back it up before Autosave writes to
            # it.  With an inherited baseline this is an ordinary backup.
            self._make_backup(events, database_path, "save" if inherited else "baseline")
        except BackupCancelled:
            events.append(
                SessionEvent("info", "backup_cancelled", f"Autosave skipped backing up {self._name}: cancelled.")
            )
        except Exception as exc:  # the save itself must still happen
            self._backup_failures += 1
            events.append(
                SessionEvent(
                    "warn",
                    "baseline_failed",
                    f"Autosave could not back up {self._name} before its first autosave: {describe_error(exc)}. "
                    "Saving anyway.",
                )
            )

    def _prune(self, events: list[SessionEvent], location: BackupLocation, newest: str, now: float) -> None:
        config = self._config
        protect = tuple(path for path in (newest, self._baseline) if path)
        try:
            pruned = prune_backups(
                location.directory,
                location.name,
                config.naming,
                config.retention_policy(self._utc_offset(now)),
                protect=protect,
                now=now,
            )
        except Exception as exc:  # the new backup stays valid whatever happens here
            events.append(
                SessionEvent(
                    "warn",
                    "prune_failed",
                    f"Autosave could not remove old backups of {self._name}: {describe_error(exc)}.",
                )
            )
        else:
            if pruned.deleted:
                count = len(pruned.deleted)
                events.append(
                    SessionEvent(
                        "debug", "pruned", f"Autosave removed {count} old backup{'s' if count != 1 else ''} of {self._name}."
                    )
                )
            self._report_size_limit(events, pruned)
            for failed_path, reason in pruned.failed[:MAX_REPORTED_PRUNE_FAILURES]:
                events.append(
                    SessionEvent("warn", "prune_failed", f"Autosave could not remove the old backup {failed_path}: {reason}.")
                )
        try:
            remove_stale_temp_files(location.directory, now)
        except Exception:  # best-effort cleanup of interrupted copies
            pass

    def _report_size_limit(self, events: list[SessionEvent], pruned: PruneResult) -> None:
        """Warn once when the size limit removed backups the retention tiers wanted."""
        dropped = pruned.dropped_by_size
        if dropped <= 0:
            self._size_limited = 0
            self._notices.discard("size_limited")
            return
        self._size_limited = dropped
        limit = self._config.max_backup_bytes
        limit_text = f" ({_mib(limit)})" if limit is not None else ""
        reach = ""
        # The as-opened backup is protected and often far older than the rest:
        # the history the size limit shortened is the other kept backups.
        history = [backup for backup in pruned.kept if backup.path != self._baseline]
        if history:
            apart = "apart from the as-opened backup, " if len(history) != len(pruned.kept) else ""
            reach = f"; {apart}the kept history reaches back only to {format_time(history[-1].timestamp)}"
        self._notice(
            events,
            "size_limited",
            "warn",
            f"Autosave removed {dropped} backup{'s' if dropped != 1 else ''} of {self._name} that the retention "
            f"settings would keep, to stay within the backup size limit{limit_text}{reach}.",
        )

    def _fail_backup(self, events: list[SessionEvent], detail: str) -> None:
        self._backup_failures += 1
        self._last_error = f"Backup failed: {detail}"
        self._backup_state = ("failed", f"The last backup failed: {detail}.")
        events.append(SessionEvent("error", "backup_failed", f"Autosave could not back up {self._name}: {detail}."))

    def _snapshot(self) -> SessionStatus:
        scheduler = self._scheduler
        now = scheduler.now
        suspension = self._suspension
        location = self.location()
        state = self._backup_state
        if not self._config.backups_enabled:
            state = ("off", "Backups are turned off (Keep Rolling Backups).")
        return SessionStatus(
            name=self._name,
            automatic=self._automatic,
            state=scheduler.state.value,
            suspended=None if suspension is None else suspension[0],
            modified=bool(self._view.modified) if self._view is not None else False,
            database_path=self._database_path,
            backup_directory=None if location is None else location.directory,
            seconds_until_save=None if now is None else scheduler.seconds_until_due(now),
            last_save=self._last_save,
            last_backup=self._last_backup,
            saves=scheduler.saves,
            save_failures=scheduler.total_failures,
            backups=self._backups,
            backup_failures=self._backup_failures,
            deferrals=scheduler.deferrals,
            last_error=self._last_error,
            finished=self.finished,
            backup_state=None if state is None else state[0],
            backup_note=None if state is None else state[1],
            baseline=self._baseline,
            held=self._held,
            origin=self._origin,
            last_backup_time=self._last_backup_time,
            size_limited=self._size_limited,
        )

    def _refresh(self) -> None:
        self._status = self._snapshot()

    def status_with_inventory(self) -> SessionStatus:
        """:attr:`status` with :attr:`SessionStatus.inventory` filled in."""
        return replace(self._status, inventory=self.inventory())


def _manual_summary(done: str, outcome: str, detail: str | None) -> tuple[str, str]:
    """``(level, message)`` telling the user what a save they asked for did."""
    if outcome == "ok":
        return "info", f"Autosave {done} and backed it up to {detail}."
    if outcome == "off":
        return "info", f"Autosave {done}. No backup was made: Keep Rolling Backups is turned off."
    if outcome == "skipped":
        return "warn", f"Autosave {done}, but made no backup: {detail}."
    if outcome == "cancelled":
        return "info", f"Autosave {done}; the backup was cancelled."
    return "warn", f"Autosave {done}, but the backup failed: {detail or 'unknown error'}."


def reason_notice(reason: str, name: str, path: str | None = None) -> tuple[str, str, str]:
    """``(kind, level, message)`` explaining why a file without a database is not saved.

    ``path`` is the database path that already exists (``database_exists`` only).
    """
    if reason == "no_database":
        return (
            reason,
            "info",
            f"{name} has no database yet, so Autosave cannot save it. Save it once (File > Save), "
            "or turn on the 'Create Missing Databases' setting.",
        )
    if reason == "cannot_create":
        return (
            reason,
            "info",
            f"{name} has no database yet and Autosave does not create one for it (it belongs to a "
            "project or was extracted from a container). Save it once to enable autosave.",
        )
    where = path if path else "the database file next to it"
    return (
        "database_exists",
        "warn",
        f"Autosave does not create a database for {name}: {where} already exists and is never "
        "overwritten. Open that database instead, or save this file under another name.",
    )
