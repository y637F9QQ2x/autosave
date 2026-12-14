"""bn_adapter: project files, save options, progress, settings scopes, messages,
background tasks, opening files and folders, and the save notification."""

from __future__ import annotations

import json
import os
import sys

import pytest

from autosave import bn_adapter as adapter
from autosave.core.layout import ProjectLocation
from autosave.storage.session import SaveResult


def allow():
    return True


# ------------------------------------------------------------------ projects


def test_project_databases_are_named_after_their_project_file(bn, tmp_path):
    view = bn.open_project_database(str(tmp_path / "Case.bnpr"), name="malware.exe")
    status = adapter.probe(view)
    assert status.database_path == view.file.filename and os.path.basename(status.database_path) == "4c9a01e2b7d34f0e"
    assert status.backup_name == "malware.exe.bndb" and status.name == "malware.exe"
    assert status.project == ProjectLocation(str(tmp_path / "Case.bnpr"), view.file.project_file.project.id,
                                             view.file.project_file.id)
    assert status.can_create_database is False


def test_unreadable_projects_fall_back_to_the_user_directory(bn, tmp_path):
    class Broken:
        name = "x.exe"
        id = "f"

        @property
        def project(self):
            raise RuntimeError("project closed")

    file = bn.FakeFileMetadata(str(tmp_path / "internal"), has_database=True, project_file=Broken(), display_name="x")
    view = bn.FakeBinaryView(b"", file=file, view_type="PE")
    status = adapter.probe(view)
    assert status.backup_name == "x.exe.bndb"
    assert status.project.project_path.startswith(bn.user_directory())

    class Nameless(Broken):
        @property
        def name(self):
            raise RuntimeError("gone")

    file.project_file = Nameless()
    assert adapter.probe(view).backup_name == "internal.bndb"


def test_project_fallback_without_a_user_directory(bn, tmp_path, monkeypatch):
    class Broken:
        name = "x.exe"

        @property
        def project(self):
            raise RuntimeError("project closed")

    def no_directory():
        raise RuntimeError("core not loaded")

    monkeypatch.setattr(bn, "user_directory", no_directory)
    name, location = adapter._project_backups(Broken(), str(tmp_path / "internal"))
    assert name == "x.exe.bndb" and location is None


def test_project_binaries_without_a_database(bn, tmp_path):
    file = bn.FakeFileMetadata(str(tmp_path / "raw"), project_file=object(), display_name="raw.exe")
    status = adapter.probe(bn.FakeBinaryView(b"", file=file, view_type="PE"))
    assert status.database_path is None and status.backup_name is None and status.project is None


# ------------------------------------------------------------- save options


def test_trim_snapshots_and_progress_are_passed_to_binary_ninja(bn, tmp_path):
    view = bn.open_database(str(tmp_path / "sample.exe.bndb"))
    ops = adapter.BinaryViewOps(view)
    seen = []
    assert ops.save(allow, trim_snapshots=True, progress=lambda done, total: seen.append((done, total))) is SaveResult.SAVED
    (settings,) = view.file.save_settings
    assert settings.is_option_set(bn.SaveOption.TrimSnapshots) and not settings.is_option_set("RemoveUndoData")
    assert seen == [(0, 2), (1, 2), (2, 2)]
    assert ops.save(allow) is SaveResult.SAVED
    assert view.file.save_settings[-1] is None  # the defaults

    def broken_progress(done, total):
        raise RuntimeError("status bar gone")

    assert ops.save(allow, progress=broken_progress) is SaveResult.SAVED  # never aborts the write


def test_save_settings_feature_detection(bn, monkeypatch):
    assert adapter.save_settings(False) is None
    assert adapter.save_settings(True).is_option_set(bn.SaveOption.TrimSnapshots)
    monkeypatch.delattr(bn, "SaveSettings")
    assert adapter.save_settings(True) is None  # an older Binary Ninja
    monkeypatch.undo()

    class Refusing:
        def set_option(self, option):
            raise RuntimeError("unsupported")

    monkeypatch.setattr(bn, "SaveSettings", Refusing)
    assert adapter.save_settings(True) is None


def test_create_database_never_overwrites_a_file_that_appeared_meanwhile(bn, tmp_path):
    view = bn.open_binary(str(tmp_path / "sample.exe"))
    ops = adapter.BinaryViewOps(view)
    path = tmp_path / "sample.exe.bndb"
    path.write_bytes(b"someone else's database")
    with pytest.raises(FileExistsError) as caught:
        ops.create_database(str(path), allow)
    assert caught.value.filename == str(path) and "never overwritten" in caught.value.strerror
    assert path.read_bytes() == b"someone else's database" and view.file.saves == []
    path.unlink()
    assert ops.create_database(str(path), allow, trim_snapshots=True, progress=lambda d, t: None) is SaveResult.SAVED
    assert view.file.save_settings[-1].is_option_set(bn.SaveOption.TrimSnapshots)


# ----------------------------------------------------------------- settings


def test_per_file_settings_never_override_the_users(bn, tmp_path):
    """Even a setting registered without "ignore" (as Autosave 1.0.1 did): Binary Ninja copies it into
    each file's resource scope when the file is first opened, but Autosave reads the user's value."""
    settings = bn.Settings()
    settings.register_group("autosave", "Autosave")
    properties = {"title": "x", "type": "number", "default": 300, "description": "x"}
    assert settings.register_setting("autosave.intervalSeconds", json.dumps(properties))
    one = bn.open_database(str(tmp_path / "one.bndb"))
    two = bn.open_database(str(tmp_path / "two.bndb"))
    assert bn.Settings.resource_values[(two.file.session_id, "autosave.intervalSeconds")] == 300  # copied on open
    assert settings.set_integer("autosave.intervalSeconds", 900, one, bn.SettingsScope.SettingsResourceScope)
    assert settings.get_integer("autosave.intervalSeconds", one) == 900  # Binary Ninja would use it for the file
    settings.set_integer("autosave.intervalSeconds", 600)  # the user's setting, changed after both were opened
    assert settings.get_integer("autosave.intervalSeconds", two) == 300  # the copy shadows the change
    assert adapter.read_config()[0].interval == 600  # Autosave follows the user, for every file
    assert not hasattr(adapter.BinaryViewOps(one), "read_config")
    assert not hasattr(adapter.BinaryViewOps(two), "read_config")


# ----------------------------------------------------------------- messages


def test_messages_for_the_user(bn):
    adapter.show_message("warn", "Careful.")
    adapter.notify_user("error", "It failed.")
    assert [(box["text"], box["icon"]) for box in bn.message_boxes] == [
        ("Careful.", bn.MessageBoxIcon.WarningIcon), ("It failed.", bn.MessageBoxIcon.ErrorIcon)]
    assert bn.main_thread_actions == ["async"]  # queued, never waited for
    adapter.show_message("something", "Plain.")
    assert bn.message_boxes[-1]["icon"] == bn.MessageBoxIcon.InformationIcon
    bn.set_ui_enabled(False)
    adapter.show_message("info", "Headless one.")
    adapter.notify_user("warn", "Headless two.")
    assert len(bn.message_boxes) == 3
    assert bn.logs("info", "Headless one.") and bn.logs("warn", "Headless two.")


def test_notifications_fall_back_to_the_log(bn, monkeypatch):
    def broken(func):
        raise RuntimeError("no main thread")

    monkeypatch.setattr(bn, "execute_on_main_thread", broken)
    adapter.notify_user("info", "Logged instead.")
    assert bn.logs("info", "Logged instead.") and bn.message_boxes == []


# ---------------------------------------------------------- background tasks


def test_jobs_get_progress_and_a_cancel_button(bn):
    class Job:
        cancellable = True

        def __init__(self):
            self.progress = None
            self.seen = []

        def bind(self, progress):
            self.progress = progress

        def __call__(self):
            self.progress.report("Autosave: backing up x (50%)")
            self.seen.append(self.progress.cancelled)

    job = Job()
    adapter.run_in_background(job, "Autosave: backing up x")
    (task,) = bn.BackgroundTaskThread.started
    assert task.can_cancel and task.progress_history == ["Autosave: backing up x", "Autosave: backing up x (50%)"]
    assert job.seen == [False]
    bn.BackgroundTaskThread.cancel_on_start = True
    second = Job()
    adapter.run_in_background(second, "Autosave: backing up x")
    assert second.seen == [True]


def test_task_progress_survives_a_broken_task():
    class Broken:
        @property
        def cancelled(self):
            raise RuntimeError("gone")

    assert adapter._TaskProgress(Broken()).cancelled is False


def test_start_in_background(bn):
    order = []
    adapter.start_in_background(lambda: order.append("task"), "Autosave: restoring", lambda: order.append("done"))
    assert order == ["task", "done"] and not bn.BackgroundTaskThread.started[0].can_cancel

    def failing():
        raise ValueError("copy failed")

    def broken_follow_up():
        raise RuntimeError("follow-up failed")

    adapter.start_in_background(failing, "x", lambda: order.append("after failure"))
    assert order[-1] == "after failure"
    adapter.start_in_background(lambda: None, "x", broken_follow_up)
    assert bn.logs("error", "Autosave task follow-up failed")


# --------------------------------------------------------- files and folders


def test_open_file(bn, ui):
    assert adapter.open_file("C:\\x.bndb") is True and ui.UIContext.opened == ["C:\\x.bndb"]
    ui.UIContext.active = False
    assert adapter.open_file("C:\\y.bndb") is False
    bn.set_ui_enabled(False)
    assert adapter.open_file("C:\\z.bndb") is False
    assert ui.UIContext.opened == ["C:\\x.bndb"]


def test_open_file_failures(bn, ui, monkeypatch):
    def refuse(self, path, openOptions=False):
        raise RuntimeError("cannot open")

    monkeypatch.setattr(ui.UIContext, "openFilename", refuse)
    assert adapter.open_file("C:\\x.bndb") is False
    monkeypatch.setattr(ui.UIContext, "openFilename", lambda self, path, openOptions=False: False)
    assert adapter.open_file("C:\\x.bndb") is False


def test_reveal_folder(bn, tmp_path, monkeypatch):
    from PySide6 import QtGui

    assert adapter.reveal_folder(str(tmp_path)) is True
    (url,) = QtGui.QDesktopServices.opened
    assert url.local_path == str(tmp_path)
    QtGui.QDesktopServices.succeed = False
    assert adapter.reveal_folder(str(tmp_path)) is False
    monkeypatch.setitem(sys.modules, "PySide6.QtGui", None)
    assert adapter.reveal_folder(str(tmp_path)) is False
    bn.set_ui_enabled(False)
    assert adapter.reveal_folder(str(tmp_path)) is False


# ------------------------------------------------------------------- saves


def test_the_save_notification_is_forwarded(bn, ui, tmp_path):
    calls = []
    hooks = adapter.install_ui_hooks(
        on_open=lambda file, frame: None,
        on_before_close=lambda file, frame: None,
        on_after_close=lambda file, frame: None,
        on_activity=lambda frame: None,
        on_after_save=lambda file, frame: calls.append((file, frame)),
    )
    view = bn.open_database(str(tmp_path / "sample.exe.bndb"))
    file, frame = ui.simulate_open(view)
    ui.simulate_save(file, frame)
    assert calls == [(file, frame)] and view.file.saves[-1]["kind"] == "snapshot"
    adapter.uninstall_ui_hooks(hooks)
    quiet = adapter.install_ui_hooks(on_open=lambda f, fr: None, on_before_close=lambda f, fr: None,
                                     on_after_close=lambda f, fr: None, on_activity=lambda fr: None)
    ui.simulate_save(file, frame)  # no handler: nothing happens
    ui.simulate_save(file, None)
    adapter.uninstall_ui_hooks(quiet)
