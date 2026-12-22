"""Binary Ninja registration for Autosave: settings, commands and UI hooks."""

from __future__ import annotations

import collections
import functools
import json
import os
import time
import traceback
from datetime import datetime
from typing import Any, Callable

import binaryninja as bn

from . import bn_adapter as adapter
from .core.config import AutosaveConfig, config_field
from .core.errors import BackupCancelled
from .core.layout import new_database_path
from .core.naming import split_name
from .core.report import format_age, format_duration, format_local_time, format_size, render_markdown, render_text
from .core.retention import BackupInfo
from .storage.rotation import list_backups, restore_copy
from .storage.service import AutosaveService
from .storage.session import AUTO, CLOSING, USER, BackupLocation, backup_location, describe_error, reason_notice

__all__ = ["register"]

TITLE = "Autosave"
MENU = "Autosave\\"
SETTINGS_GROUP = "autosave"
UNAVAILABLE = (
    "Autosave is off in this session: it could not subscribe to the file open and close notifications "
    "of the user interface."
)


def _number(attribute: str, title: str, description: str) -> dict[str, Any]:
    item = config_field(attribute)
    return {
        "title": title,
        "type": "number",
        "default": getattr(AutosaveConfig(), attribute),
        "minValue": item.minimum,
        "maxValue": item.maximum,
        "description": description,
    }


def _boolean(attribute: str, title: str, description: str) -> dict[str, Any]:
    return {"title": title, "type": "boolean", "default": getattr(AutosaveConfig(), attribute), "description": description}


USER_ONLY_SCOPES = ("SettingsProjectScope", "SettingsResourceScope")


def _user_only(properties: dict[str, Any]) -> dict[str, Any]:
    """``properties`` of a setting that can only be set in the user's settings."""
    return {**properties, "ignore": list(USER_ONLY_SCOPES)}


# Every setting comes from the user's settings only (USER_SCOPE_KEYS): each one
# ignores Binary Ninja's project and resource scopes.  Binary Ninja copies every
# setting that does not into a file's resource scope when the file is first opened
# (and keeps it in the database), after which a change in the user's settings would
# no longer reach that file.  It also keeps a database or project from someone else
# from redirecting or enlarging the backups or turning autosaving on for itself.
# A single file is kept from being autosaved with Disable for This File instead
# (stored in the file's own metadata, see core/view_state.py).
_SETTINGS: tuple[tuple[str, dict[str, Any]], ...] = (
    (
        "autosave.enabled",
        _boolean(
            "auto_start",
            "Start Automatically",
            "Autosave every file opened in the user interface. Turning this off also stops autosaving the open "
            "files it started; files enabled with Plugins > Autosave > Enable for This File keep autosaving. "
            "To keep one file from being autosaved, use Plugins > Autosave > Disable for This File.",
        ),
    ),
    (
        "autosave.intervalSeconds",
        _number(
            "interval",
            "Save Delay (Seconds)",
            "A file with unsaved changes is saved this many seconds after the first change was seen. Later "
            "changes do not push the save back.",
        ),
    ),
    (
        "autosave.maxDeferSeconds",
        _number(
            "max_defer",
            "Longest Postponement During Analysis (Seconds)",
            "Saves that fall due while analysis is running are postponed. After this many seconds "
            "the file is saved anyway. 0 waits until analysis is idle.",
        ),
    ),
    (
        "autosave.createDatabase",
        _boolean(
            "create_database",
            "Create Missing Databases",
            "When a modified file has no database yet, create <file>.bndb next to it. "
            "An existing file is never overwritten, and files in projects or containers are skipped.",
        ),
    ),
    (
        "autosave.trimSnapshots",
        _boolean(
            "trim_snapshots",
            "Trim Snapshots When Saving",
            "Every save adds a snapshot (with undo data) to the database, so frequent autosaves make it, and "
            "every backup of it, grow. When on, Binary Ninja trims older snapshots while autosaving: the "
            "database stays smaller, but its snapshot history is dropped.",
        ),
    ),
    (
        "autosave.backupsEnabled",
        _boolean(
            "backups_enabled",
            "Keep Rolling Backups",
            "Copy the database into the backup folder after every autosave, after Save and Back Up Now, and "
            "after the file was saved some other way (File > Save).",
        ),
    ),
    (
        "autosave.baselineBackup",
        _boolean(
            "baseline_backup",
            "Back Up Before the First Autosave",
            "Before Autosave first writes to a database after it was opened, back the database up as it was. "
            "Skipped when a backup made after its last change already exists.",
        ),
    ),
    (
        "autosave.backupDirectory",
        {
            "title": "Backup Folder",
            "type": "string",
            "default": "",
            "description": "Empty: a folder named <database>.backups next to each database (for files in a "
            "project: <project folder>.autosave-backups next to the project). Otherwise each database gets "
            "its own subfolder in this folder. A relative path is relative to the database's folder.",
            "uiSelectionAction": "directory",
        },
    ),
    (
        "autosave.backupNaming",
        {
            "title": "Backup File Name",
            "type": "string",
            "default": AutosaveConfig().naming,
            "description": "Template for backup file names. {stem} is the database name without its "
            "extension (required), {timestamp} the UTC time of the backup (required), {ext} the "
            "extension. {{ and }} are literal braces.",
        },
    ),
    (
        "autosave.maxBackups",
        _number(
            "max_backups",
            "Recent Backups to Keep",
            "The newest backups of each database are always kept (within the size limit). Older ones are "
            "deleted unless the hourly or daily backups keep them.",
        ),
    ),
    (
        "autosave.keepHourly",
        _number(
            "keep_hourly",
            "Hourly Backups (Hours)",
            "Also keep the newest backup of each hour for this many hours, counted back from the newest "
            "backup. 0 keeps no hourly backups.",
        ),
    ),
    (
        "autosave.keepDaily",
        _number(
            "keep_daily",
            "Daily Backups (Days)",
            "Also keep the newest backup of each day (local time) for this many days, counted back from the "
            "newest backup. 0 keeps no daily backups.",
        ),
    ),
    (
        "autosave.maxBackupSizeMiB",
        _number(
            "max_backup_mib",
            "Backup Size Limit (MiB)",
            "Total size of the kept backups of each database. The oldest backups are deleted first, "
            "and no backup is made of a database larger than the limit. 0 means no limit.",
        ),
    ),
    (
        "autosave.thoroughCheck",
        _boolean(
            "thorough_check",
            "Thorough Backup Check",
            "Every backup is checked with SQLite's quick check before it is kept, and a damaged copy is "
            "discarded without deleting older backups. When on, the slower full integrity check is used.",
        ),
    ),
)
SETTINGS: tuple[tuple[str, dict[str, Any]], ...] = tuple((key, _user_only(properties)) for key, properties in _SETTINGS)
"""``(key, properties)`` of every setting as registered: all of them user settings only."""
_DATABASE_FILTER = "Binary Ninja Database (*.bndb);;All Files (*)"
"""Name filter of the save dialog for a restored copy (a Qt file-dialog filter)."""
LARGE_CHOICE_THRESHOLD = 50
"""Restore a Backup lists more backups than this in a filterable list
(``get_large_choice_input``) instead of a combo box."""

_REGISTERED = False
_SERVICE: AutosaveService | None = None
_UI_HOOKS: Any = None
_UI_REQUIRED = False


class _Unavailable(Exception):
    """Autosave cannot run in this session."""


# -------------------------------------------------------------------- helpers


def service() -> AutosaveService:
    if _SERVICE is None:
        raise _Unavailable("Autosave is not registered.")
    return _SERVICE


def sessions_allowed() -> bool:
    """In the UI, sessions need the close notifications (see :mod:`.bn_adapter`)."""
    return _SERVICE is not None and (not _UI_REQUIRED or _UI_HOOKS is not None)


def _require_sessions() -> AutosaveService:
    if not sessions_allowed():
        raise _Unavailable(
            "Autosave is unavailable: it could not subscribe to the file open and close notifications of the "
            "user interface."
        )
    return service()


def _command(title: str) -> Callable[[Callable[[Any], None]], Callable[[Any], None]]:
    """Commands never raise into Binary Ninja: problems are logged."""

    def decorate(func: Callable[[Any], None]) -> Callable[[Any], None]:
        @functools.wraps(func)
        def wrapper(bv: Any) -> None:
            try:
                func(bv)
            except _Unavailable as exc:
                adapter.log_event("error", str(exc))
            except Exception:
                adapter.log_event("error", f"Autosave {title} failed:\n{traceback.format_exc()}")

        return wrapper

    return decorate


def _guard(predicate: Callable[[Any], bool]) -> Callable[[Any], bool]:
    """is_valid callbacks must never raise."""

    @functools.wraps(predicate)
    def wrapper(bv: Any) -> bool:
        try:
            return bool(predicate(bv))
        except Exception:
            return False

    return wrapper


def _target(bv: Any) -> tuple[Any, int, str]:
    view = adapter.primary_view(bv)
    return view, adapter.session_key(view), adapter.display_name(view)


def _now() -> float:
    return _SERVICE.wall_time() if _SERVICE is not None else time.time()


def _settings() -> AutosaveConfig:
    """The current settings (the user's: they apply to every file alike)."""
    return adapter.read_config()[0]


def _save_problem(view: Any, config: AutosaveConfig) -> str | None:
    """Why Autosave cannot save ``view`` right now (``None``: it can)."""
    status = adapter.probe(view)
    if status.closed or status.database_path:
        return None
    name = status.name or adapter.display_name(view)
    if not config.create_database:
        return reason_notice("no_database", name)[2]
    if not status.can_create_database or not status.original_path:
        return reason_notice("cannot_create", name)[2]
    if new_database_path(status.original_path, os.path.lexists) is None:
        return reason_notice("database_exists", name, status.original_path + ".bndb")[2]
    return None


def _location(view: Any) -> tuple[BackupLocation | None, AutosaveConfig, bool]:
    """``(where the backups of view go, the settings, whether it is in a project)``."""
    config = _settings()
    status = adapter.probe(view)
    if status.closed:
        return None, config, False
    location = backup_location(status.database_path, config, backup_name=status.backup_name, project=status.project)
    return location, config, status.project is not None


def _newest_first(location: BackupLocation, config: AutosaveConfig) -> list[BackupInfo]:
    return list(reversed(list_backups(location.directory, location.name, config.naming)))


def _then_on_main_thread(title: str, label: str, gather: Callable[[], Any], show: Callable[[Any], None]) -> None:
    """Run ``gather`` in a background task, then ``show`` its result on the main
    thread.  ``gather`` reads backup folders, which can block for a long time (a
    network folder that stopped answering); the user interface must not wait for
    it.  The task can be cancelled (its result is then thrown away).  Failures are
    logged like a command's."""
    task = _Gather(gather)

    def follow() -> None:
        try:
            if task.cancelled:
                adapter.log_event("info", f"Autosave {title} was cancelled.")
            elif task.error is not None:
                adapter.log_event("error", f"Autosave {title} failed:\n{task.error}")
            else:
                show(task.value)
        except Exception:
            adapter.log_event("error", f"Autosave {title} failed:\n{traceback.format_exc()}")

    adapter.start_in_background(task, label, lambda: bn.execute_on_main_thread(follow))


class _Gather:
    """Reads backup folders in a background task the user can cancel."""

    cancellable = True

    def __init__(self, gather: Callable[[], Any]) -> None:
        self._gather = gather
        self._progress: Any = None
        self.value: Any = None
        self.error: str | None = None

    def bind(self, progress: Any) -> None:
        """Called by the background task with its progress text and Cancel button."""
        self._progress = progress

    @property
    def cancelled(self) -> bool:
        progress = self._progress
        return progress is not None and bool(progress.cancelled)

    def __call__(self) -> None:
        if self.cancelled:
            return
        try:
            self.value = self._gather()
        except Exception:
            self.error = traceback.format_exc()


# ------------------------------------------------------------------- commands


@_command("Enable for This File")
def enable_for_file(bv: Any) -> None:
    autosave = _require_sessions()
    view, key, name = _target(bv)
    config = autosave.refresh_config(force=True)
    when = f"unsaved changes are saved {format_duration(config.interval)} after the first change"
    if autosave.add(key, adapter.BinaryViewOps(view), name=name, automatic=True, origin=USER):
        adapter.log_event("info", f"Autosave enabled for {name}: {when}.")
    else:
        adapter.log_event("info", f"Autosave is already enabled for {name}.")
    if adapter.never_autosave(view):
        if adapter.set_never_autosave(view, False):
            adapter.log_event("info", f"Autosave will also start for {name} again when it is opened.")
        else:
            adapter.log_event("warn", f"Autosave could not clear the choice to keep {name} from being autosaved.")
    problem = _save_problem(view, config)
    if problem is not None:
        adapter.show_message("warn", f"Autosave is enabled for {name}, but it cannot save it yet.\n\n{problem}")


@_command("Disable for This File")
def disable_for_file(bv: Any) -> None:
    view, key, name = _target(bv)
    if not service().remove(key, opt_out=True):
        adapter.log_event("info", f"Autosave was not enabled for {name}.")
        return
    adapter.log_event("info", f"Autosave disabled for {name} until it is closed.")
    keep_off = adapter.ask_yes_no(
        f"Autosave is off for {name} until it is closed.\n\nAlso keep it off when {name} is opened again? "
        "The choice is stored in its database when the file is next saved; Plugins > Autosave > Enable for "
        "This File turns autosaving back on."
    )
    if not keep_off:
        return
    if adapter.set_never_autosave(view, True):
        adapter.log_event(
            "info", f"Autosave stays off for {name} when it is opened again (once its database has been saved)."
        )
    else:
        adapter.log_event("warn", f"Autosave could not store the choice to keep {name} from being autosaved.")


@_command("Save and Back Up Now")
def save_now(bv: Any) -> None:
    autosave = _require_sessions()
    view, key, name = _target(bv)
    config = autosave.refresh_config(force=True)
    problem = _save_problem(view, config)
    if problem is not None:
        adapter.show_message("warn", problem)
        return
    autosave.request_save(key, adapter.BinaryViewOps(view), name=name)
    what = "Saving and backing up" if config.backups_enabled else "Saving (backups are turned off)"
    adapter.log_event("info", f"Autosave: {what} {name}...")


@_command("Pause All Files")
def pause_all(bv: Any) -> None:
    count = _require_sessions().pause_all()
    adapter.log_event(
        "info",
        f"Autosave paused ({count} open file{'s' if count != 1 else ''}): nothing is saved or backed up "
        "automatically until Plugins > Autosave > Resume All Files (or until Binary Ninja restarts).",
    )


@_command("Resume All Files")
def resume_all(bv: Any) -> None:
    count = service().resume_all()
    adapter.log_event("info", f"Autosave resumed ({count} open file{'s' if count != 1 else ''}).")


@_command("Open Backup Folder")
def open_backup_folder(bv: Any) -> None:
    view, _, name = _target(bv)
    location, _, _ = _location(view)
    if location is None:
        adapter.show_message("info", f"{name} has no database yet, so there are no backups of it.")
        return
    directory = location.directory

    def show(exists: bool) -> None:
        if not exists:
            adapter.show_message("info", f"There are no backups of {name} yet. They will be kept in:\n\n{directory}")
        elif not adapter.reveal_folder(directory):
            adapter.show_message("info", f"The backups of {name} are in:\n\n{directory}")

    _then_on_main_thread(
        "Open Backup Folder", f"Autosave: looking for the backups of {name}", lambda: os.path.isdir(directory), show
    )


def _restore_name(location: BackupLocation, backup: BackupInfo, in_project: bool) -> str:
    """The suggested file name of a restored copy: next to the database, or for a
    project file (whose database lives in the project's internal storage) next to
    the project's backup folder."""
    stem, ext = split_name(location.name)
    try:
        stamp = datetime.fromtimestamp(backup.timestamp).strftime("%Y%m%d-%H%M%S")
    except (OverflowError, OSError, ValueError):
        stamp = "backup"
    if in_project:
        folder = os.path.dirname(os.path.dirname(location.directory))
    else:
        folder = os.path.dirname(os.path.abspath(location.database_path))
    return os.path.join(folder, f"{stem}.restored-{stamp}{ext or '.bndb'}")


def _same_file(first: str, second: str) -> bool:
    """Whether two paths name one file (or folder): the same path, a link or hard
    link to it, or a spelling the file system treats as the same (such as other
    letter case on a case-insensitive file system)."""
    try:
        if os.path.lexists(first) and os.path.lexists(second):
            try:
                return os.path.samefile(first, second)
            except OSError:
                pass
        return os.path.normcase(os.path.realpath(first)) == os.path.normcase(os.path.realpath(second))
    except (OSError, ValueError):
        return first == second


def _in_folder(path: str, folder: str) -> bool:
    """Whether ``path`` lies directly inside ``folder``."""
    try:
        parent = os.path.dirname(os.path.abspath(path))
    except (OSError, ValueError):
        return False
    return _same_file(parent, folder)


def _backup_choices(backups: list[BackupInfo], now: float, baseline: str | None) -> list[str]:
    """One line per backup: local time, age and size; backups with the same line
    (made within the same second) also show their file name."""
    labels = []
    for backup in backups:
        label = f"{format_local_time(backup.timestamp, now=now)} ({format_age(now - backup.timestamp)}), {format_size(backup.size)}"
        if backup.path == baseline:
            label += ", as opened (before the first autosave)"
        labels.append(label)
    counts = collections.Counter(labels)
    # Binary Ninja encodes every choice as Latin-1 ('charmap'), so characters
    # outside it (a database named in CJK or Cyrillic, say) become '?'. The
    # timestamp in the file name still tells the backups apart.
    return [
        _latin1(f"{label} - {os.path.basename(backup.path)}") if counts[label] > 1 else _latin1(label)
        for label, backup in zip(labels, backups)
    ]


def _latin1(text: str) -> str:
    """``text`` with every character Latin-1 cannot encode replaced by '?'."""
    return text.encode("latin-1", "replace").decode("latin-1")


@_command("Restore a Backup")
def restore_backup(bv: Any) -> None:
    view, key, name = _target(bv)
    location, config, in_project = _location(view)
    if location is None:
        adapter.show_message("info", f"{name} has no database yet, so there are no backups of it.")
        return
    _then_on_main_thread(
        "Restore a Backup",
        f"Autosave: listing the backups of {name}",
        lambda: _newest_first(location, config),
        lambda backups: _offer_backups(key, name, location, in_project, backups),
    )


def _offer_backups(key: Any, name: str, location: BackupLocation, in_project: bool, backups: list[BackupInfo]) -> None:
    """Restore a Backup, on the main thread once the backups are listed."""
    if not backups:
        adapter.show_message("info", f"No backups of {name} were found in:\n\n{location.directory}")
        return
    status = service().status(key) if _SERVICE is not None else None
    choices = _backup_choices(backups, _now(), None if status is None else status.baseline)
    if len(choices) > LARGE_CHOICE_THRESHOLD and hasattr(bn, "get_large_choice_input"):
        # A combo box with hundreds of rows is hard to use: this list can be filtered.
        # Its prompt is the text of the dialog's button in the UI.
        index = bn.get_large_choice_input("Restore", "Restore a Backup", choices)
    else:
        index = bn.get_choice_input(f"Backups of {name}, newest first:", "Restore a Backup", choices)
    if index is None or not 0 <= int(index) < len(backups):
        return
    chosen = backups[int(index)]
    target = bn.get_save_filename_input(
        "Save the restored copy as", _DATABASE_FILTER, _restore_name(location, chosen, in_project)
    )
    if isinstance(target, bytes):
        target = target.decode("utf-8", "replace")
    if not target:
        return
    target = str(target)
    added_extension = not target.lower().endswith(".bndb")
    if added_extension:
        target += ".bndb"
    # Never replace a database that is open (this one, or another file Autosave
    # handles: on Linux and macOS Binary Ninja would go on writing the replaced
    # file, and that work would be lost) or a backup, and never write into the
    # backup folder, where the copy would be taken for a backup and pruned.
    protected = [location.database_path, chosen.path]
    if _SERVICE is not None:
        protected += [other.database_path for other in _SERVICE.statuses() if other.database_path]
    if any(_same_file(target, path) for path in protected) or _in_folder(target, location.directory):
        adapter.show_message(
            "warn",
            "The restored copy needs a new file name: Autosave never replaces the open database or the "
            "backup itself. The database stays as it is; restore again and choose another name.",
        )
        return
    # The save dialog only confirmed replacing the name as typed; a file with the
    # extension added is another file, so ask before replacing it (headless,
    # nobody can answer, and it is kept).
    if added_extension and os.path.lexists(target):
        if not adapter.ask_yes_no(f"{target} already exists. Replace it with the restored copy?"):
            adapter.log_event(
                "info",
                f"Autosave did not restore the backup of {name}: {target} already exists and was kept. "
                "Restore again and choose another name.",
            )
            return
    outcome: dict[str, Any] = {}
    job = _RestoreJob(chosen.path, target, name, outcome)

    def finished() -> None:
        bn.execute_on_main_thread(
            lambda: _after_restore(name, chosen, target, outcome.get("error"), bool(outcome.get("cancelled")))
        )

    adapter.start_in_background(job, f"Autosave: restoring a backup of {name}", finished)


class _RestoreJob:
    """Copies a backup to its new file in a background task, with progress and Cancel."""

    cancellable = True

    def __init__(self, source: str, target: str, name: str, outcome: dict[str, Any]) -> None:
        self._source = source
        self._target = target
        self._name = name
        self._outcome = outcome
        self._progress: Any = None

    def bind(self, progress: Any) -> None:
        """Called by the background task with its progress text and Cancel button."""
        self._progress = progress

    def _report(self, done: int, total: int) -> bool:
        progress = self._progress
        if progress is None:
            return True
        if total > 0:
            percent = max(0, min(100, done * 100 // total))
            try:
                progress.report(f"Autosave: restoring a backup of {self._name} ({percent}%)")
            except Exception:  # the status bar must never break the copy
                pass
        return not progress.cancelled

    def __call__(self) -> None:
        try:
            restore_copy(self._source, self._target, progress=self._report)
        except BackupCancelled:
            self._outcome["cancelled"] = True  # restore_copy removed its temporary file
        except Exception as exc:
            self._outcome["error"] = describe_error(exc)


def _after_restore(name: str, backup: BackupInfo, target: str, error: str | None, cancelled: bool = False) -> None:
    try:
        if cancelled:
            adapter.show_message("info", f"The restore of {name} was cancelled; nothing was written.")
            return
        if error is not None:
            adapter.show_message("error", f"Autosave could not restore the backup of {name}: {error}.")
            return
        when = format_local_time(backup.timestamp, now=_now())
        answer = bn.show_message_box(
            TITLE,
            f"The backup of {name} from {when} was copied to:\n\n{target}\n\nOpen it now?",
            bn.MessageBoxButtonSet.YesNoButtonSet,
            bn.MessageBoxIcon.QuestionIcon,
        )
        if answer == bn.MessageBoxButtonResult.YesButton and not adapter.open_file(target):
            adapter.show_message("info", f"Open the restored copy with File > Open:\n\n{target}")
    except Exception:
        adapter.log_event("error", f"Autosave Restore a Backup failed:\n{traceback.format_exc()}")


def _status_notes(autosave: AutosaveService, config: AutosaveConfig) -> list[str]:
    notes = []
    if not sessions_allowed():
        notes.append(UNAVAILABLE)
    elif not config.auto_start:
        notes.append(
            "Start Automatically is off: files are autosaved only after Plugins > Autosave > Enable for This File."
        )
    if autosave.paused:
        notes.append(
            "All files are paused: nothing is saved or backed up automatically until Plugins > Autosave > "
            "Resume All Files."
        )
    if not config.backups_enabled:
        notes.append("Keep Rolling Backups is off: no backups are made.")
    return notes


def _why_not_autosaved(autosave: AutosaveService, view: Any, key: int) -> str:
    if not sessions_allowed():
        return "Autosave is off in this session (see above)."
    if autosave.opted_out(key):
        return "Disable for This File was used. Enable for This File turns autosave back on."
    if adapter.never_autosave(view):
        return (
            "Disable for This File was used, and kept for later openings (stored in its database). "
            "Enable for This File turns autosave back on."
        )
    config = _settings()
    if not config.auto_start:
        return "Start Automatically is off. Use Plugins > Autosave > Enable for This File."
    problem = _save_problem(view, config)
    if problem is not None:
        return problem
    if not adapter.ui_enabled():
        return "Only files opened in the user interface are autosaved automatically. Use Enable for This File."
    return "It was opened before Autosave was ready. Use Plugins > Autosave > Enable for This File."


@_command("Show Status")
def show_status(bv: Any) -> None:
    autosave = service()
    config = autosave.refresh_config(force=True)
    others: list[tuple[str, str]] = []
    try:
        view, key, name = _target(bv)
    except Exception:
        view = None
    if view is not None and not autosave.contains(key):
        others.append((name, _why_not_autosaved(autosave, view, key)))

    def show(statuses: Any) -> None:
        options = {
            "interval": config.interval,
            "now": autosave.wall_time(),
            "notes": _status_notes(autosave, config),
            "others": others,
            "history": config.history_description,
        }
        bn.show_markdown_report("Autosave Status", render_markdown(statuses, **options), render_text(statuses, **options))

    _then_on_main_thread(
        "Show Status", "Autosave: reading the backup folders", lambda: autosave.statuses(inventory=True), show
    )


@_guard
def _can_enable(bv: Any) -> bool:
    return sessions_allowed() and not service().is_automatic(_target(bv)[1])


@_guard
def _can_disable(bv: Any) -> bool:
    return service().is_automatic(_target(bv)[1])


@_guard
def _can_save(bv: Any) -> bool:
    return sessions_allowed() and _target(bv)[1] is not None


@_guard
def _can_pause(bv: Any) -> bool:
    _target(bv)  # offered with a file open, like every Autosave command
    return sessions_allowed() and not service().paused


@_guard
def _can_resume(bv: Any) -> bool:
    _target(bv)
    return service().paused


@_guard
def _has_database(bv: Any) -> bool:
    view = _target(bv)[0]
    status = adapter.probe(view)
    return not status.closed and bool(status.database_path)


def command_table() -> list[tuple[str, str, Callable[[Any], None], Callable[[Any], bool] | None]]:
    """``(name, description, action, is_valid)`` for every command."""
    return [
        (MENU + "Enable for This File", "Autosave this file and keep rolling backups", enable_for_file, _can_enable),
        (
            MENU + "Disable for This File",
            "Stop autosaving this file until it is closed (optionally also when it is opened again)",
            disable_for_file,
            _can_disable,
        ),
        (
            MENU + "Save and Back Up Now",
            "Save this file's database now and back it up (when Keep Rolling Backups is on)",
            save_now,
            _can_save,
        ),
        (MENU + "Show Status", "Show what Autosave is doing for each file and the backups on disk", show_status, None),
        (
            MENU + "Pause All Files",
            "Stop autosaving and backing up every file until Resume All Files (or until Binary Ninja restarts)",
            pause_all,
            _can_pause,
        ),
        (MENU + "Resume All Files", "Resume autosaving after Pause All Files", resume_all, _can_resume),
        (MENU + "Open Backup Folder", "Show the folder with this file's backups", open_backup_folder, _has_database),
        (
            MENU + "Restore a Backup...",
            "Pick a backup of this file and save it as a new database (the open one is not changed)",
            restore_backup,
            _has_database,
        ),
    ]


# ------------------------------------------------------------------- UI hooks


def _adopt(autosave: AutosaveService, view: Any) -> None:
    """Autosave ``view`` if Start Automatically applies to it."""
    view, key, name = _target(view)
    if autosave.opted_out(key) or not _settings().auto_start or adapter.never_autosave(view):
        return
    autosave.add(key, adapter.BinaryViewOps(view), name=name, automatic=True, origin=AUTO)


def _on_open(file: Any, frame: Any) -> None:
    autosave = service()
    # The worker refreshes settings only while it runs; read them now.
    autosave.refresh_config(force=True)
    view = adapter.view_from_ui(file, frame)
    if view is None:
        return
    _adopt(autosave, view)


def _on_after_save(file: Any, frame: Any) -> None:
    key = adapter.key_from_ui(file, frame)
    if key is not None:
        service().request_backup(key)  # saved with File > Save: back up what was saved


def _on_before_close(file: Any, frame: Any) -> None:
    key = adapter.key_from_ui(file, frame)
    if key is None:
        service().suspend_all(CLOSING)  # cannot tell which file closes: pause them all
    else:
        service().suspend(key, CLOSING)


def _on_after_close(file: Any, frame: Any) -> None:
    key = adapter.key_from_ui(file, frame)
    if key is not None:
        service().forget(key)


def _on_activity(frame: Any) -> None:
    autosave = service()
    closing = autosave.has_suspended(CLOSING)
    if not closing and not autosave.adopting:
        return  # the common case: nothing to do
    key = adapter.key_from_ui(None, frame)
    if key is None:
        return
    if closing:
        autosave.resume(key, CLOSING)  # the file is still in use: its close was cancelled
    if autosave.adopting and not autosave.contains(key):
        view = adapter.view_from_ui(None, frame)
        if view is not None:
            _adopt(autosave, view)  # Start Automatically was turned on while it was open


# --------------------------------------------------------------- registration


def _register_settings() -> None:
    settings = bn.Settings()
    settings.register_group(SETTINGS_GROUP, TITLE)
    for key, properties in SETTINGS:
        if not settings.register_setting(key, json.dumps(properties)):
            adapter.log_event("warn", f"Autosave could not register the setting {key}.")


def register(*, threaded: bool = True) -> bool:
    """Register settings, commands and UI hooks once; later calls return False.

    ``threaded=False`` leaves the worker thread off (the caller drives
    ``service().run_once()``); it exists for tests.
    """
    global _REGISTERED, _SERVICE, _UI_HOOKS, _UI_REQUIRED
    if _REGISTERED:
        return False
    _REGISTERED = True
    _register_settings()
    _SERVICE = AutosaveService(
        config_provider=adapter.read_config,
        on_event=adapter.log_event,
        on_notify=adapter.notify_user,
        runner=adapter.run_in_background,
        threaded=threaded,
    )
    for name, description, action, is_valid in command_table():
        bn.PluginCommand.register(name, description, action, is_valid)
    _UI_REQUIRED = adapter.ui_enabled()
    if _UI_REQUIRED:
        _UI_HOOKS = adapter.install_ui_hooks(
            on_open=_on_open,
            on_before_close=_on_before_close,
            on_after_close=_on_after_close,
            on_activity=_on_activity,
            on_after_save=_on_after_save,
        )
        if _UI_HOOKS is None:
            adapter.log_event(
                "warn",
                "Autosave could not subscribe to the file open and close notifications of the user "
                "interface, so it stays off in this session.",
            )
    return True
