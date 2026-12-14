"""Binary Ninja glue: view state, saving, settings, logging and UI notifications.

This is the only module besides ``plugin.py`` that talks to Binary Ninja.  It turns
views into :class:`~.storage.session.ViewStatus` objects for the autosave sessions
and performs the saves they ask for.

Saves run on Binary Ninja's main thread (Binary Ninja runs database saves there
anyway).  Right before saving, still on the main thread, the session's guard is
checked and the save is skipped while a modal dialog is open.  The "save changes?"
prompt shown when a file is closed is such a dialog, and closing a file suspends
its session first, so changes the user chose to discard are not saved behind their
back.
"""

from __future__ import annotations

import errno
import os
import traceback
from typing import Any, Callable

import binaryninja as bn

from .core.config import SETTING_FIELDS, AutosaveConfig, coerce_config
from .core.layout import ProjectLocation, backup_file_name, path_key
from .core.view_state import STATE_KEY, ViewState, format_view_state, parse_view_state
from .storage.session import SaveResult, ViewStatus

__all__ = [
    "BUSY_STATES",
    "LOGGER_NAME",
    "SETTINGS_PREFIX",
    "BinaryViewOps",
    "ask_yes_no",
    "display_name",
    "install_ui_hooks",
    "is_busy",
    "is_main_thread",
    "key_from_ui",
    "log_event",
    "modal_dialog_active",
    "never_autosave",
    "notify_user",
    "open_file",
    "primary_view",
    "probe",
    "read_config",
    "read_settings",
    "reveal_folder",
    "run_in_background",
    "run_on_main_thread",
    "save_settings",
    "session_key",
    "set_never_autosave",
    "start_in_background",
    "ui_enabled",
    "uninstall_ui_hooks",
    "view_from_ui",
]

LOGGER_NAME = "Autosave"
SETTINGS_PREFIX = "autosave."
BUSY_STATES = frozenset({"DiscoveryState", "DisassembleState", "AnalyzeState", "ExtendedAnalyzeState"})
"""Analysis states during which saves are postponed (matched by name)."""
_FIRST_BUSY_STATE_VALUE = 3
"""Fallback for states without a name: every Binary Ninja version numbers the
busy states 3 and up (Initial = 0, Hold = 1, Idle = 2)."""
TITLE = "Autosave"

_LOG_FUNCTIONS = {"debug": "log_debug", "info": "log_info", "warn": "log_warn", "error": "log_error"}
_ICONS = {"info": "InformationIcon", "warn": "WarningIcon", "error": "ErrorIcon"}


# ------------------------------------------------------------------ helpers


def ui_enabled() -> bool:
    try:
        return bool(bn.core_ui_enabled())
    except Exception:
        return False


def is_main_thread() -> bool:
    try:
        return bool(bn.is_main_thread())
    except Exception:
        return False


def run_on_main_thread(func: Callable[[], None]) -> None:
    """Run ``func`` on Binary Ninja's main thread and wait for it (inline when headless)."""
    if ui_enabled() and not is_main_thread():
        bn.execute_on_main_thread_and_wait(func)
    else:
        func()


def modal_dialog_active() -> bool:
    """Whether a modal dialog is open in the UI (call on the main thread)."""
    if not ui_enabled():
        return False
    try:
        import binaryninjaui  # noqa: F401  (Binary Ninja's own Qt bindings come first)
        from PySide6.QtWidgets import QApplication
    except Exception:
        return False
    try:
        return QApplication.activeModalWidget() is not None
    except Exception:
        return False


def log_event(level: str, message: str) -> None:
    function = getattr(bn, _LOG_FUNCTIONS.get(level, "log_info"))
    function(message, LOGGER_NAME)


def show_message(level: str, message: str) -> None:
    """A message box right now (call on the main thread); logged when headless."""
    if not ui_enabled():
        log_event(level, message)
        return
    icon = getattr(bn.MessageBoxIcon, _ICONS.get(level, "InformationIcon"))
    bn.show_message_box(TITLE, message, bn.MessageBoxButtonSet.OKButtonSet, icon)


def ask_yes_no(question: str) -> bool:
    """Ask ``question`` in a Yes/No message box (call on the main thread); False
    headless, when the box cannot be shown, or when the answer is not Yes."""
    if not ui_enabled():
        return False
    try:
        answer = bn.show_message_box(
            TITLE, question, bn.MessageBoxButtonSet.YesNoButtonSet, bn.MessageBoxIcon.QuestionIcon
        )
        return answer == bn.MessageBoxButtonResult.YesButton
    except Exception:
        return False


def notify_user(level: str, message: str) -> None:
    """Tell the user the outcome of something they asked for, without blocking.

    In the UI a message box is queued on the main thread (the worker thread never
    waits for the user to close it); headless, the message is logged.
    """
    if not ui_enabled():
        log_event(level, message)
        return
    try:
        bn.execute_on_main_thread(lambda: show_message(level, message))
    except Exception:
        log_event(level, message)


class _TaskProgress:
    """What a running job sees of its background task: its text and Cancel button."""

    def __init__(self, task: Any) -> None:
        self._task = task

    def report(self, text: str) -> None:
        self._task.progress = text

    @property
    def cancelled(self) -> bool:
        try:
            return bool(self._task.cancelled)
        except Exception:
            return False


class _Operation(bn.BackgroundTaskThread):
    """A save or backup, shown in the status bar while it runs."""

    def __init__(self, task: Callable[[], None], label: str, on_done: Callable[[], None] | None = None) -> None:
        bn.BackgroundTaskThread.__init__(self, label, bool(getattr(task, "cancellable", False)))
        self._task = task
        self._on_done = on_done
        self.error: BaseException | None = None
        bind = getattr(task, "bind", None)
        if callable(bind):
            bind(_TaskProgress(self))

    def run(self) -> None:
        try:
            self._task()
        except BaseException as exc:  # re-raised by run_in_background in the caller
            self.error = exc
        finally:
            if self._on_done is not None:
                try:
                    self._on_done()
                except Exception:
                    log_event("error", f"Autosave task follow-up failed:\n{traceback.format_exc()}")


def run_in_background(task: Callable[[], None], label: str) -> None:
    """Run ``task`` as a Binary Ninja background task and wait until it is done.

    A task with a ``bind(progress)`` method gets to update the status-bar text and
    see the Cancel button (shown when the task has ``cancellable = True``).
    """
    operation = _Operation(task, label)
    operation.start()
    operation.join()
    if operation.error is not None:
        raise operation.error


def start_in_background(task: Callable[[], None], label: str, on_done: Callable[[], None] | None = None) -> None:
    """Run ``task`` as a background task without waiting; ``on_done`` runs after it."""
    _Operation(task, label, on_done).start()


# ------------------------------------------------------------------ settings


def read_settings() -> dict[str, Any]:
    """Current values of the registered ``autosave.*`` settings, from the user's
    settings only (see :data:`~.core.config.USER_SCOPE_KEYS`).

    Every Autosave setting is registered to ignore Binary Ninja's project and
    resource scopes, so Binary Ninja never copies them into a file's database, and
    they are always read without a resource: a value a database or project already
    carries (saved by an older version of Autosave, or crafted) is never used.
    """
    settings = bn.Settings()
    values: dict[str, Any] = {}
    for item in SETTING_FIELDS:
        key = SETTINGS_PREFIX + item.key
        try:
            if not settings.contains(key):
                continue
            if item.kind == "bool":
                values[item.key] = settings.get_bool(key, None)
            elif item.kind == "int":
                values[item.key] = settings.get_integer(key, None)
            else:
                values[item.key] = settings.get_string(key, None)
        except Exception:
            continue
    return values


def read_config() -> tuple[AutosaveConfig, tuple[str, ...]]:
    """The user's Autosave settings; they apply to every file."""
    return coerce_config(read_settings())


# ------------------------------------------------------------ per-file state


def _view_state(bv: Any) -> ViewState:
    """What Autosave stored in ``bv``'s database; the default when nothing usable is there."""
    try:
        value = bv.query_metadata(STATE_KEY)
    except Exception:  # KeyError when nothing is stored; anything else counts the same
        return ViewState()
    return parse_view_state(value)


def never_autosave(bv: Any) -> bool:
    """Whether Disable for This File was chosen for later openings of ``bv`` too."""
    return _view_state(bv).never_autosave


def set_never_autosave(bv: Any, never: bool) -> bool:
    """Store (or remove) that choice in ``bv``'s metadata; it reaches the database
    with the file's next save.  False when Binary Ninja refused it."""
    try:
        if never:
            bv.store_metadata(STATE_KEY, format_view_state(ViewState(never_autosave=True)))
        else:
            bv.remove_metadata(STATE_KEY)
    except Exception:
        return False
    return True


def save_settings(trim_snapshots: bool) -> Any:
    """``SaveSettings`` that trim the snapshot history, or ``None`` for the defaults
    (also when this Binary Ninja has no such option)."""
    if not trim_snapshots:
        return None
    factory = getattr(bn, "SaveSettings", None)
    option = getattr(getattr(bn, "SaveOption", None), "TrimSnapshots", None)
    if factory is None or option is None:
        return None
    try:
        settings = factory()
        settings.set_option(option)
    except Exception:
        return None
    return settings


# --------------------------------------------------------------------- views


def session_key(bv: Any) -> int:
    """Identifies the file of a view: every view of one file shares the key."""
    return int(bv.file.session_id)


def display_name(bv: Any) -> str:
    file = getattr(bv, "file", None)
    try:
        if getattr(file, "project_file", None) is not None:
            name = str(file.display_name or "")
            if name:
                return name
    except Exception:
        pass
    try:
        filename = str(file.filename or "")
    except Exception:
        filename = ""
    if filename:
        return os.path.basename(filename) or filename
    try:
        return str(file.display_name or "") or "untitled"
    except Exception:
        return "untitled"


def primary_view(bv: Any) -> Any:
    """The analysis view of the file (``bv`` itself unless it is the Raw view)."""
    try:
        if getattr(bv, "view_type", None) != "Raw":
            return bv
        file = bv.file
        for name in list(file.existing_views):
            if name == "Raw":
                continue
            other = file.get_view_of_type(name)
            if other is not None:
                return other
    except Exception:
        pass
    return bv


def is_busy(bv: Any) -> bool:
    """Whether analysis is running."""
    try:
        state = bv.analysis_progress.state
    except Exception:
        return False
    name = getattr(state, "name", None)
    if isinstance(name, str):
        return name in BUSY_STATES
    try:
        return int(state) >= _FIRST_BUSY_STATE_VALUE
    except (TypeError, ValueError):
        return False


def _project_backups(project_file: Any, filename: str) -> tuple[str | None, ProjectLocation | None]:
    """``(backup name, project location)`` for a database inside a project.

    Backups are named after the project file's name, not its internal storage
    name, and kept outside the project folder.  When the project cannot be read,
    they go to a folder in Binary Ninja's user directory instead.
    """
    try:
        name = backup_file_name(str(project_file.name or "") or os.path.basename(filename))
    except Exception:
        name = backup_file_name(os.path.basename(filename))
    try:
        project = project_file.project
        location = ProjectLocation(str(project.path), str(project.id), str(project_file.id))
    except Exception:
        try:
            base = os.path.join(str(bn.user_directory()), "autosave-project-backups", "unknown-project")
            location = ProjectLocation(base, "unknown", path_key(filename))
        except Exception:
            location = None
    return name, location


def probe(bv: Any) -> ViewStatus:
    """What an autosave session needs to know about ``bv`` right now."""
    file = bv.file
    name = display_name(bv)
    if file.raw is None:  # the file was closed
        return ViewStatus(closed=True, name=name)
    has_database = bool(file.has_database)
    filename = str(file.filename or "")
    database_path = filename if has_database and filename else None
    original = None if has_database else (filename or str(file.original_filename or "") or None)
    project_file = getattr(file, "project_file", None)
    can_create = project_file is None and not bool(getattr(file, "is_container_entry", False))
    backup_name, project = (None, None)
    if project_file is not None and database_path is not None:
        backup_name, project = _project_backups(project_file, database_path)
    return ViewStatus(
        closed=False,
        modified=bool(file.modified),
        busy=is_busy(bv),
        database_path=database_path,
        original_path=original,
        name=name,
        can_create_database=can_create,
        backup_name=backup_name,
        project=project,
    )


def _guarded(operation: Callable[[], Any], guard: Callable[[], bool]) -> SaveResult:
    outcome: dict[str, Any] = {}

    def action() -> None:
        try:
            if not guard() or modal_dialog_active():
                outcome["result"] = SaveResult.SKIPPED
                return
            outcome["result"] = SaveResult.SAVED if operation() else SaveResult.FAILED
        except Exception as exc:
            outcome["error"] = exc

    run_on_main_thread(action)
    if "error" in outcome:
        raise outcome["error"]
    if "result" not in outcome:
        raise RuntimeError("Binary Ninja did not run the save on its main thread")
    return outcome["result"]


def _progress_func(progress: Callable[[int, int], bool] | None) -> Callable[[int, int], bool] | None:
    if progress is None:
        return None

    def report(current: int, total: int) -> bool:
        try:
            progress(int(current), int(total))
        except Exception:
            pass
        return True  # never abort a database write halfway

    return report


class BinaryViewOps:
    """The view operations of an autosave session, for a Binary Ninja view."""

    def __init__(self, bv: Any) -> None:
        self._bv = bv

    @property
    def view(self) -> Any:
        return self._bv

    def probe(self) -> ViewStatus:
        return probe(self._bv)

    # No read_config(): every Autosave setting is the user's, so the service uses
    # its user-wide configuration for every file.

    def save(
        self,
        guard: Callable[[], bool],
        *,
        trim_snapshots: bool = False,
        progress: Callable[[int, int], bool] | None = None,
    ) -> SaveResult:
        settings = save_settings(trim_snapshots)
        report = _progress_func(progress)
        return _guarded(lambda: self._bv.save_auto_snapshot(report, settings), guard)

    def create_database(
        self,
        path: str,
        guard: Callable[[], bool],
        *,
        trim_snapshots: bool = False,
        progress: Callable[[int, int], bool] | None = None,
    ) -> SaveResult:
        settings = save_settings(trim_snapshots)
        report = _progress_func(progress)

        def create() -> bool:
            # Checked again right before writing: a file that appeared since the
            # worker chose the name is never overwritten.
            if os.path.lexists(path):
                raise FileExistsError(errno.EEXIST, "already exists and is never overwritten", path)
            return self._bv.create_database(path, report, settings)

        return _guarded(create, guard)


# ------------------------------------------------------------------------- UI


def _metadata_key(metadata: Any) -> int | None:
    try:
        return int(metadata.session_id)
    except Exception:
        return None


def key_from_ui(file: Any = None, frame: Any = None) -> int | None:
    """The session key of a UI ``FileContext`` and/or ``ViewFrame``."""
    if file is not None:
        try:
            key = _metadata_key(file.getMetadata())
            if key is not None:
                return key
        except Exception:
            pass
    if frame is not None:
        try:
            view = frame.getCurrentBinaryView()
            if view is not None:
                return session_key(view)
        except Exception:
            pass
        try:
            key = _metadata_key(frame.getFileContext().getMetadata())
            if key is not None:
                return key
        except Exception:
            pass
    return None


def view_from_ui(file: Any = None, frame: Any = None) -> Any:
    """The current view of a UI ``ViewFrame`` (or of a ``FileContext``'s frame)."""
    frames = [frame]
    if file is not None:
        try:
            frames.append(file.getCurrentViewFrame())
        except Exception:
            pass
    for candidate in frames:
        if candidate is None:
            continue
        try:
            view = candidate.getCurrentBinaryView()
        except Exception:
            continue
        if view is not None:
            return view
    return None


def open_file(path: str) -> bool:
    """Open ``path`` in a new tab of the active window; False when that is impossible."""
    if not ui_enabled():
        return False
    try:
        import binaryninjaui as ui

        context = ui.UIContext.activeContext()
        if context is None:
            return False
        return context.openFilename(path) is not False
    except Exception:
        return False


def reveal_folder(path: str) -> bool:
    """Show the folder ``path`` in the system's file manager; False when that is impossible."""
    if not ui_enabled():
        return False
    try:
        import binaryninjaui  # noqa: F401  (Binary Ninja's own Qt bindings come first)
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        return bool(QDesktopServices.openUrl(QUrl.fromLocalFile(path)))
    except Exception:
        return False


def _call(handler: Callable[..., None], *args: Any) -> None:
    try:
        handler(*args)
    except Exception:
        log_event("error", f"Autosave UI handler failed:\n{traceback.format_exc()}")


def install_ui_hooks(
    *,
    on_open: Callable[[Any, Any], None],
    on_before_close: Callable[[Any, Any], None],
    on_after_close: Callable[[Any, Any], None],
    on_activity: Callable[[Any], None],
    on_after_save: Callable[[Any, Any], None] | None = None,
) -> Any:
    """Subscribe to file open/save/close notifications; ``None`` when that is impossible."""
    if not ui_enabled():
        return None
    try:
        import binaryninjaui as ui
    except Exception:
        return None

    class _Hooks(ui.UIContextNotification):
        def __init__(self) -> None:
            ui.UIContextNotification.__init__(self)

        def OnAfterOpenFile(self, context: Any, file: Any, frame: Any) -> None:
            _call(on_open, file, frame)

        def OnAfterSaveFile(self, context: Any, file: Any, frame: Any) -> None:
            if on_after_save is not None:
                _call(on_after_save, file, frame)

        def OnBeforeCloseFile(self, context: Any, file: Any, frame: Any) -> bool:
            _call(on_before_close, file, frame)
            return True  # never block closing

        def OnAfterCloseFile(self, context: Any, file: Any, frame: Any) -> None:
            _call(on_after_close, file, frame)

        def OnViewChange(self, context: Any, frame: Any, view_type: Any) -> None:
            _call(on_activity, frame)

        def OnAddressChange(self, context: Any, frame: Any, view: Any, location: Any) -> None:
            _call(on_activity, frame)

    try:
        hooks = _Hooks()
        ui.UIContext.registerNotification(hooks)
    except Exception:
        return None
    return hooks


def uninstall_ui_hooks(hooks: Any) -> None:
    if hooks is None:
        return
    try:
        import binaryninjaui as ui

        ui.UIContext.unregisterNotification(hooks)
    except Exception:
        pass
