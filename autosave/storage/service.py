"""All autosave sessions and the worker that drives them.

One daemon thread polls every session every ``poll_interval`` seconds (and right
away when woken by a request).  The cheap part of a pass (reading view state and
advancing the scheduler) runs on that thread; saves and backups are handed to the
``runner``, which the plugin uses to run them as Binary Ninja background tasks.
The service lock only ever guards the session table, never a save, so calls from
the UI thread return immediately even while a save is in progress.

Configuration: the provider gives the user-wide settings; a session whose view
operations offer ``read_config()`` reads its own whenever the user-wide settings
are reloaded (the Binary Ninja adapter offers none: every Autosave setting is the
user's, so all of its sessions use the user-wide settings).  Sessions
started automatically end when Start Automatically is turned off, and once it is
turned on again, :attr:`AutosaveService.adopting` tells the UI to start sessions
for files that are already open.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Hashable
from typing import Callable

from ..core.config import AutosaveConfig
from ..core.scheduler import Action
from .session import (
    AUTO,
    CLOSING,
    NO_PROGRESS,
    USER,
    AutosaveSession,
    Progress,
    SessionEvent,
    SessionStatus,
    ViewOps,
    describe_error,
)

__all__ = ["DEFAULT_POLL_INTERVAL", "AutosaveService", "ConfigProvider", "EventSink", "Job", "Runner"]

DEFAULT_POLL_INTERVAL = 2.0

ConfigProvider = Callable[[], "tuple[AutosaveConfig, tuple[str, ...]]"]
EventSink = Callable[[str, str], None]
Runner = Callable[[Callable[[], None], str], None]


def _run_inline(task: Callable[[], None], label: str) -> None:
    task()


class Job:
    """A save or backup handed to the runner.

    Calling it does the work.  A runner that can show progress and offer a Cancel
    button calls :meth:`bind` first (``cancellable`` says the job honours it).
    """

    cancellable = True

    def __init__(self, session: AutosaveSession, action: Action) -> None:
        self.session = session
        self.action = action
        self.events: list[SessionEvent] = []
        self.progress: Progress = NO_PROGRESS

    def bind(self, progress: Progress) -> None:
        self.progress = progress

    def __call__(self) -> None:
        self.events.extend(self.session.perform(self.action, self.progress))


class AutosaveService:
    """Owns the sessions (keyed by any hashable id) and the worker thread."""

    def __init__(
        self,
        *,
        config: AutosaveConfig | None = None,
        config_provider: ConfigProvider | None = None,
        on_event: EventSink | None = None,
        runner: Runner | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        config_refresh: float = 10.0,
        close_resume_after: float = 120.0,
        path_exists: Callable[[str], bool] = os.path.lexists,
        threaded: bool = True,
        on_notify: EventSink | None = None,
    ) -> None:
        if config is not None and not isinstance(config, AutosaveConfig):
            raise TypeError("config must be an AutosaveConfig")
        for value, name in ((poll_interval, "poll_interval"), (config_refresh, "config_refresh")):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= 3600:
                raise ValueError(f"{name} must be between 0 and 3600 seconds")
        if isinstance(close_resume_after, bool) or not isinstance(close_resume_after, (int, float)) or close_resume_after < 0:
            raise ValueError("close_resume_after must be a non-negative number of seconds")
        self._lock = threading.Lock()
        self._config_lock = threading.Lock()
        self._sessions: dict[Hashable, AutosaveSession] = {}
        self._provider = config_provider
        self._on_event = on_event
        self._runner = runner or _run_inline
        self._clock = clock
        self._wall_clock = wall_clock
        self._poll_interval = float(poll_interval)
        self._config_refresh = float(config_refresh)
        self._close_resume_after = float(close_resume_after)
        self._path_exists = path_exists
        self._threaded = bool(threaded)
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._config = config if config is not None else AutosaveConfig()
        self._warnings: tuple[str, ...] = ()
        self._reported_view_warnings: set[str] = set()
        self._config_loaded_at: float | None = None
        self._generation = 0
        self._on_notify = on_notify
        self._paused = False
        self._adopting = False
        self._opted_out: set[Hashable] = set()
        self._baselines: dict[Hashable, str] = {}
        """The as-opened backup of each open file whose session ended, so that a
        later session of the same file keeps it protected (until :meth:`forget`)."""
        if config_provider is not None:
            self.refresh_config(force=True)

    # ---------------------------------------------------------- configuration

    @property
    def config(self) -> AutosaveConfig:
        return self._config

    def set_config(self, config: AutosaveConfig) -> None:
        if not isinstance(config, AutosaveConfig):
            raise TypeError("config must be an AutosaveConfig")
        self._config = config

    def refresh_config(self, *, force: bool = False) -> AutosaveConfig:
        """Reload the configuration from the provider (at most every ``config_refresh`` s)."""
        if self._provider is None:
            return self._config
        with self._config_lock:  # the UI thread and the worker may both refresh
            now = self._clock()
            if not force and self._config_loaded_at is not None and now - self._config_loaded_at < self._config_refresh:
                return self._config
            self._config_loaded_at = now
            try:
                config, warnings = self._provider()
                if not isinstance(config, AutosaveConfig):
                    raise TypeError("the configuration provider returned no AutosaveConfig")
                warnings = tuple(str(warning) for warning in warnings)
            except Exception as exc:
                self._emit(
                    [SessionEvent("warn", "config", f"Autosave could not read its settings: {describe_error(exc)}")]
                )
                return self._config
            new = [warning for warning in warnings if warning not in self._warnings]
            self._warnings = warnings
            if config.auto_start and not self._config.auto_start:
                self._adopting = True  # files opened while it was off can be picked up now
            elif not config.auto_start:
                self._adopting = False
            self._config = config
            self._generation += 1
        self._emit([SessionEvent("warn", "config", f"Autosave setting {warning}") for warning in new])
        return config

    def wall_time(self) -> float:
        """The current wall-clock time (POSIX seconds) as the service sees it."""
        return float(self._wall_clock())

    @property
    def adopting(self) -> bool:
        """Start Automatically was turned on while files were open: the UI should
        start sessions for open files it sees activity in."""
        return self._adopting

    def config_for(self, session: AutosaveSession) -> AutosaveConfig:
        """The configuration that applies to ``session`` (its file's own settings
        when its view operations can read them, else the user-wide ones)."""
        reader = getattr(session.ops, "read_config", None)
        if reader is None:
            return self._config
        cached = session.view_config
        if cached is not None and cached[1] == self._generation:
            return cached[0]
        try:
            config, warnings = reader()
            if not isinstance(config, AutosaveConfig):
                raise TypeError("read_config() returned no AutosaveConfig")
            warnings = tuple(str(warning) for warning in warnings)
        except Exception as exc:
            self._emit(
                [SessionEvent("debug", "config", f"Autosave could not read the settings of {session.name}: {describe_error(exc)}")]
            )
            session.view_config = (self._config, self._generation)
            return self._config
        new = [warning for warning in warnings if warning not in self._reported_view_warnings and warning not in self._warnings]
        self._reported_view_warnings.update(new)
        self._emit([SessionEvent("warn", "config", f"Autosave setting of {session.name}: {warning}") for warning in new])
        session.view_config = (config, self._generation)
        return config

    # ---------------------------------------------------------------- sessions

    def _new_session(
        self, key: Hashable, ops: ViewOps, name: str, automatic: bool, origin: str, previous: AutosaveSession | None
    ) -> AutosaveSession:
        """A session for ``key`` (call with the lock held); it inherits the baseline
        backup of ``previous`` or of an earlier session of the same open file."""
        kept = self._baselines.pop(key, None)
        baseline = previous.baseline if previous is not None and previous.baseline else kept
        session = AutosaveSession(
            ops,
            self._config,
            name=name,
            automatic=automatic,
            origin=origin,
            clock=self._clock,
            wall_clock=self._wall_clock,
            path_exists=self._path_exists,
            baseline=baseline,
        )
        session.held = self._paused
        return session

    def add(self, key: Hashable, ops: ViewOps, *, name: str = "", automatic: bool = True, origin: str = USER) -> bool:
        """Start autosaving ``key``; False when it was already autosaved.

        ``origin`` is :data:`~.session.AUTO` for files picked up because Start
        Automatically is on (such sessions end when it is turned off) and
        :data:`~.session.USER` for files the user enabled.  Enabling a file
        clears an earlier :meth:`remove` with ``opt_out``.
        """
        with self._lock:
            if origin == USER:
                self._opted_out.discard(key)
            existing = self._sessions.get(key)
            if existing is not None and not existing.finished:
                changed = False
                if origin == USER and existing.origin != USER:
                    existing.origin = USER  # the user's choice outlives Start Automatically
                if automatic and not existing.automatic:
                    existing.automatic = True
                    changed = True
                if existing.suspension is not None:
                    existing.resume()
                    changed = True
                if not changed:
                    return False
            else:
                if existing is not None:
                    existing.release_files()  # a finished session is replaced
                self._sessions[key] = self._new_session(key, ops, name, automatic, origin, existing)
        self._kick()
        return True

    def remove(self, key: Hashable, *, opt_out: bool = False) -> bool:
        """Stop autosaving ``key``; a save in progress finishes, no new one starts.

        ``opt_out`` remembers the choice until :meth:`forget` (the file is closed),
        so the file is not picked up again automatically.
        """
        with self._lock:
            session = self._sessions.pop(key, None)
            if opt_out:
                self._opted_out.add(key)
            if session is not None and session.baseline:
                self._baselines[key] = session.baseline
        if session is None:
            return False
        session.stop()
        return True

    def forget(self, key: Hashable) -> None:
        """The file is gone: drop its session and any opt-out."""
        with self._lock:
            session = self._sessions.pop(key, None)
            self._opted_out.discard(key)
            self._baselines.pop(key, None)
        if session is not None:
            session.stop()

    def opted_out(self, key: Hashable) -> bool:
        with self._lock:
            return key in self._opted_out

    @property
    def paused(self) -> bool:
        """Pause All Files is in effect."""
        return self._paused

    def pause_all(self) -> int:
        """Stop saving and backing up every file (and files opened later) until
        :meth:`resume_all`; saves the user asks for still happen.  Returns how many
        files were affected."""
        with self._lock:
            self._paused = True
            sessions = list(self._sessions.values())
        for session in sessions:
            session.held = True
        return len(sessions)

    def resume_all(self) -> int:
        with self._lock:
            self._paused = False
            sessions = list(self._sessions.values())
        for session in sessions:
            session.held = False
        self._kick()
        return len(sessions)

    def clear(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
            self._baselines.clear()
        for session in sessions:
            session.stop()

    def contains(self, key: Hashable) -> bool:
        with self._lock:
            session = self._sessions.get(key)
        return session is not None and not session.finished

    def is_automatic(self, key: Hashable) -> bool:
        with self._lock:
            session = self._sessions.get(key)
        return session is not None and not session.finished and session.automatic

    def suspend(self, key: Hashable, reason: str = CLOSING) -> bool:
        with self._lock:
            session = self._sessions.get(key)
        if session is None:
            return False
        session.suspend(reason, self._clock())
        return True

    def suspend_all(self, reason: str = CLOSING) -> int:
        with self._lock:
            sessions = list(self._sessions.values())
        now = self._clock()
        for session in sessions:
            session.suspend(reason, now)
        return len(sessions)

    def resume(self, key: Hashable, reason: str | None = None) -> bool:
        """Resume ``key`` (only if it was suspended for ``reason``, when given)."""
        with self._lock:
            session = self._sessions.get(key)
        if session is None:
            return False
        suspension = session.suspension
        if suspension is None or (reason is not None and suspension[0] != reason):
            return False
        session.resume()
        self._kick()
        return True

    def has_suspended(self, reason: str | None = None) -> bool:
        with self._lock:
            sessions = list(self._sessions.values())
        for session in sessions:
            suspension = session.suspension
            if suspension is not None and (reason is None or suspension[0] == reason):
                return True
        return False

    def request_save(self, key: Hashable, ops: ViewOps | None = None, *, name: str = "") -> bool:
        """Save (and back up) ``key`` as soon as possible.

        When ``key`` is not autosaved, ``ops`` is used for a one-off session that
        ends after this save.  Returns False when there is nothing to save with.
        """
        with self._lock:
            session = self._sessions.get(key)
            if session is None or session.finished:
                if ops is None:
                    return False
                if session is not None:
                    session.release_files()  # a finished session is replaced
                session = self._new_session(key, ops, name, False, USER, session)
                self._sessions[key] = session
            session.resume()
            session.request_save()
        self._kick()
        return True

    def request_backup(self, key: Hashable) -> bool:
        """Back up ``key`` soon (it was saved outside Autosave); False when it is not autosaved."""
        with self._lock:
            session = self._sessions.get(key)
        if session is None or session.finished or not session.automatic:
            return False
        session.request_backup()
        self._kick()
        return True

    def status(self, key: Hashable) -> SessionStatus | None:
        with self._lock:
            session = self._sessions.get(key)
        return None if session is None else session.status

    def statuses(self, *, inventory: bool = False) -> list[SessionStatus]:
        """Every session's status; ``inventory`` also lists the backups on disk."""
        with self._lock:
            sessions = list(self._sessions.values())
        found = [session.status_with_inventory() if inventory else session.status for session in sessions]
        return sorted(found, key=lambda status: (status.name.lower(), status.database_path or ""))

    def __len__(self) -> int:
        with self._lock:
            return len(self._sessions)

    # ------------------------------------------------------------------ worker

    def run_once(self) -> int:
        """Poll every session once; return how many saves/backups were started."""
        self.refresh_config()
        with self._lock:
            sessions = list(self._sessions.items())
        performed = 0
        for _, session in sessions:
            performed += self._run_session(session)
        self._sweep()
        return performed

    def _run_session(self, session: AutosaveSession) -> int:
        try:
            suspension = session.suspension
            if (
                suspension is not None
                and suspension[0] == CLOSING
                and self._close_resume_after > 0
                and self._clock() - suspension[1] >= self._close_resume_after
            ):
                session.resume()  # the file was not closed after all (the close was cancelled)
            config = self.config_for(session)
            if session.origin == AUTO and not config.auto_start:
                session.stop()
                self._emit(
                    [
                        SessionEvent(
                            "info",
                            "auto_stopped",
                            f"Autosave stopped for {session.name}: Start Automatically was turned off. "
                            "Use Plugins > Autosave > Enable for This File to keep autosaving it.",
                        )
                    ]
                )
                return 0
            session.update_config(config)
            action, events = session.poll()
            self._emit(events)
            self._notify(session.take_notifications())
            if action is Action.NONE:
                return 0
            job = Job(session, action)
            verb = "saving" if action is Action.SAVE else "backing up"
            try:
                self._runner(job, f"Autosave: {verb} {session.name}")
            finally:
                self._emit(job.events)
                session.abandon_if_stuck()
                self._notify(session.take_notifications())
            return 1
        except Exception as exc:  # the worker must survive anything
            self._emit(
                [SessionEvent("error", "internal", f"Autosave failed unexpectedly for {session.name}: {describe_error(exc)}")]
            )
            try:
                session.abandon_if_stuck()
            except Exception:
                pass
            return 0

    def _sweep(self) -> None:
        with self._lock:
            finished = [(key, session) for key, session in self._sessions.items() if session.finished]
            for key, session in finished:
                del self._sessions[key]
                if session.baseline:
                    self._baselines[key] = session.baseline
        for _, session in finished:
            session.release_files()

    def _notify(self, notifications: list[tuple[str, str]]) -> None:
        if self._on_notify is None:
            return
        for level, message in notifications:
            try:
                self._on_notify(level, message)
            except Exception:
                pass

    def _emit(self, events: list[SessionEvent]) -> None:
        if self._on_event is None:
            return
        for event in events:
            try:
                self._on_event(event.level, event.message)
            except Exception:
                pass

    @property
    def running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def start(self) -> bool:
        """Start the worker thread (False when it already runs)."""
        with self._lock:  # started under the lock so two callers cannot start two workers
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop.clear()
            thread = threading.Thread(target=self._loop, name="autosave-worker", daemon=True)
            self._thread = thread
            thread.start()
        return True

    def stop(self, timeout: float | None = 5.0) -> None:
        """Ask the worker to stop and wait up to ``timeout`` seconds for it."""
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    def _kick(self) -> None:
        self._wake.set()
        if self._threaded and not self._stop.is_set() and not self.running:
            self.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            try:
                self.run_once()
            except Exception as exc:  # pragma: no cover - run_once already guards each session
                self._emit([SessionEvent("error", "internal", f"Autosave worker error: {describe_error(exc)}")])
            self._wake.wait(self._poll_interval)
