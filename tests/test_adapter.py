"""bn_adapter against the fake Binary Ninja API."""

from __future__ import annotations

import json
import sys

import pytest

from autosave import bn_adapter as adapter
from autosave.core.config import SETTING_FIELDS, AutosaveConfig
from autosave.storage.session import SaveResult, ViewStatus


@pytest.fixture
def db_view(bn, tmp_path):
    return bn.open_database(str(tmp_path / "sample.exe.bndb"))


@pytest.fixture
def raw_binary(bn, tmp_path):
    return bn.open_binary(str(tmp_path / "sample.exe"))


def allow(*_):
    return True


# ------------------------------------------------------------------ helpers


def test_ui_and_thread_wrappers(bn, monkeypatch):
    assert adapter.ui_enabled() is True
    bn.set_ui_enabled(False)
    assert adapter.ui_enabled() is False
    assert adapter.is_main_thread() is False

    def broken():
        raise RuntimeError("core not loaded")

    monkeypatch.setattr(bn, "core_ui_enabled", broken)
    monkeypatch.setattr(bn, "is_main_thread", broken)
    assert adapter.ui_enabled() is False and adapter.is_main_thread() is False


def test_run_on_main_thread(bn):
    seen = []
    adapter.run_on_main_thread(lambda: seen.append(bn.is_main_thread()))
    assert seen == [True] and bn.main_thread_actions == ["wait"]
    # Already on the main thread: run inline.
    bn.execute_on_main_thread_and_wait(lambda: adapter.run_on_main_thread(lambda: seen.append("inline")))
    assert seen[-1] == "inline" and bn.main_thread_actions == ["wait", "wait"]
    # Headless: no main-thread dispatch at all.
    bn.set_ui_enabled(False)
    adapter.run_on_main_thread(lambda: seen.append(bn.is_main_thread()))
    assert seen[-1] is False and len(bn.main_thread_actions) == 2


def test_modal_dialog_detection(bn, qt, monkeypatch):
    assert adapter.modal_dialog_active() is False
    qt.QApplication.modal_widget = object()
    assert adapter.modal_dialog_active() is True
    bn.set_ui_enabled(False)
    assert adapter.modal_dialog_active() is False  # headless: there are no dialogs
    bn.set_ui_enabled(True)

    def broken():
        raise RuntimeError("no QApplication")

    monkeypatch.setattr(qt.QApplication, "activeModalWidget", staticmethod(broken))
    assert adapter.modal_dialog_active() is False
    monkeypatch.setitem(sys.modules, "PySide6.QtWidgets", None)
    assert adapter.modal_dialog_active() is False


def test_pyside6_is_only_used_after_binaryninjaui(bn, qt, monkeypatch, tmp_path):
    """Binary Ninja's own Qt bindings come first; without them PySide6 is not touched."""
    from PySide6 import QtGui

    qt.QApplication.modal_widget = object()
    assert adapter.modal_dialog_active() is True and adapter.reveal_folder(str(tmp_path)) is True
    opened = len(QtGui.QDesktopServices.opened)
    monkeypatch.setitem(sys.modules, "binaryninjaui", None)  # the import fails
    assert adapter.ui_enabled() is True
    assert adapter.modal_dialog_active() is False
    assert adapter.reveal_folder(str(tmp_path)) is False
    assert len(QtGui.QDesktopServices.opened) == opened


def test_every_function_imports_binaryninjaui_before_pyside6():
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(adapter))
    checked = 0
    for function in [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)]:
        imports = sorted(
            (node for node in ast.walk(function) if isinstance(node, (ast.Import, ast.ImportFrom))),
            key=lambda node: (node.lineno, node.col_offset),
        )
        modules = [
            alias.name if isinstance(node, ast.Import) else node.module or ""
            for node in imports
            for alias in (node.names if isinstance(node, ast.Import) else node.names[:1])
        ]
        qt = [index for index, module in enumerate(modules) if module.split(".")[0] == "PySide6"]
        if qt:
            checked += 1
            assert "binaryninjaui" in modules[: qt[0]], function.name
    assert checked >= 2  # modal_dialog_active and reveal_folder


def test_log_event_levels(bn):
    for level in ("debug", "info", "warn", "error", "something else"):
        adapter.log_event(level, f"message {level}")
    assert bn.log_messages == [
        ("debug", "Autosave", "message debug"),
        ("info", "Autosave", "message info"),
        ("warn", "Autosave", "message warn"),
        ("error", "Autosave", "message error"),
        ("info", "Autosave", "message something else"),
    ]


def test_run_in_background(bn):
    ran = []
    adapter.run_in_background(lambda: ran.append("done"), "Autosave: saving x")
    assert ran == ["done"]
    (task,) = bn.BackgroundTaskThread.started
    assert task.progress == "Autosave: saving x" and task.finished and task.joined and not task.can_cancel

    def failing():
        raise ValueError("task failed")

    with pytest.raises(ValueError, match="task failed"):
        adapter.run_in_background(failing, "x")


# ----------------------------------------------------------------- settings


def register(bn, key: str, kind: str, default) -> None:
    settings = bn.Settings()
    settings.register_group("autosave", "Autosave")
    properties = {"title": key, "type": kind, "default": default, "description": key}
    assert settings.register_setting(f"autosave.{key}", json.dumps(properties))


def test_read_settings_only_reads_registered_settings(bn):
    assert adapter.read_settings() == {}
    assert adapter.read_config() == (AutosaveConfig(), ())
    register(bn, "enabled", "boolean", True)
    register(bn, "intervalSeconds", "number", 300)
    register(bn, "backupNaming", "string", "{stem}.{timestamp}{ext}")
    settings = bn.Settings()
    settings.set_bool("autosave.enabled", False)
    settings.set_integer("autosave.intervalSeconds", 5)
    assert adapter.read_settings() == {
        "enabled": False,
        "intervalSeconds": 5,
        "backupNaming": "{stem}.{timestamp}{ext}",
    }
    config, warnings = adapter.read_config()
    assert config.auto_start is False and config.interval == 30
    assert warnings == ("intervalSeconds: 5 is below the minimum 30; using 30",)


def test_read_settings_skips_unreadable_values(bn, monkeypatch):
    register(bn, "intervalSeconds", "number", 120)
    register(bn, "enabled", "boolean", False)

    def broken(self, key, resource=None):
        raise RuntimeError("settings backend error")

    monkeypatch.setattr(bn.Settings, "get_integer", broken)
    assert adapter.read_settings() == {"enabled": False}


def test_backup_folder_naming_and_retention_come_from_the_user_settings_only(bn, db_view, tmp_path, load_plugin,
                                                                             monkeypatch):
    """A database (resource scope) or project from someone else must not redirect or enlarge the backups,
    and no value a database carries (an older version's copy, or a crafted one) reaches any setting."""
    load_plugin()  # registers the real settings
    settings = bn.Settings()
    settings.set_string("autosave.backupDirectory", str(tmp_path / "mine"))
    session = db_view.file.session_id
    bn.Settings.resource_values.update({  # values a crafted database could carry
        (session, "autosave.backupDirectory"): r"\\attacker\share",
        (session, "autosave.backupNaming"): "{stem}-{timestamp}",
        (session, "autosave.maxBackups"): 1000,
        (session, "autosave.keepHourly"): 720,
        (session, "autosave.keepDaily"): 3650,
        (session, "autosave.maxBackupSizeMiB"): 0,
        (session, "autosave.enabled"): False,
        (session, "autosave.intervalSeconds"): 1200,
        (session, "autosave.maxDeferSeconds"): 0,
        (session, "autosave.createDatabase"): True,
        (session, "autosave.trimSnapshots"): True,
        (session, "autosave.backupsEnabled"): False,
        (session, "autosave.baselineBackup"): False,
        (session, "autosave.thoroughCheck"): True,
    })
    resources = []
    for getter in ("get_bool", "get_integer", "get_string"):
        original = getattr(bn.Settings, getter)

        def spy(self, key, resource=None, _original=original):
            resources.append(resource)
            return _original(self, key, resource)

        monkeypatch.setattr(bn.Settings, getter, spy)
    config, warnings = adapter.read_config()
    defaults = AutosaveConfig()
    assert warnings == ()
    assert len(resources) == len(SETTING_FIELDS) and set(resources) == {None}  # never read with a view
    assert config.backup_directory == str(tmp_path / "mine")
    assert (config.naming, config.max_backups, config.keep_hourly, config.keep_daily, config.max_backup_mib) == (
        defaults.naming, defaults.max_backups, defaults.keep_hourly, defaults.keep_daily, defaults.max_backup_mib)
    # The other settings are the user's too: none of the values the database carries applies.
    assert config == AutosaveConfig(backup_directory=str(tmp_path / "mine"))
    assert not hasattr(adapter.BinaryViewOps(db_view), "read_config")  # sessions use the user-wide settings
    # No setting can be stored per file in the first place.
    scope = bn.SettingsScope.SettingsResourceScope
    assert not settings.set_string("autosave.backupDirectory", r"\\other\share", db_view, scope)
    assert not settings.set_integer("autosave.intervalSeconds", 600, db_view, scope)
    assert not settings.set_bool("autosave.enabled", True, db_view, scope)


# -------------------------------------------------------------------- views


def test_session_key_and_names(bn, db_view, raw_binary, tmp_path):
    assert adapter.session_key(db_view) == db_view.file.session_id
    assert adapter.session_key(db_view.file.raw) == adapter.session_key(db_view)
    assert adapter.display_name(db_view) == "sample.exe.bndb"
    assert adapter.display_name(raw_binary) == "sample.exe"
    project = bn.FakeBinaryView(b"", file=bn.FakeFileMetadata(str(tmp_path / "f3a9.bin"), project_file=object(),
                                                                 display_name="malware.exe"))
    assert adapter.display_name(project) == "malware.exe"
    unnamed = bn.FakeBinaryView(b"", file=bn.FakeFileMetadata("", display_name="memory"))
    assert adapter.display_name(unnamed) == "memory"
    assert adapter.display_name(bn.FakeBinaryView(b"")) == "untitled"
    assert adapter.display_name(object()) == "untitled"


def test_primary_view(bn, db_view):
    raw = db_view.file.raw
    assert adapter.primary_view(db_view) is db_view
    assert adapter.primary_view(raw) is db_view
    lonely = bn.FakeBinaryView(b"\x00")
    assert adapter.primary_view(lonely) is lonely
    broken = bn.FakeBinaryView(b"\x00")
    broken.file = None
    assert adapter.primary_view(broken) is broken


@pytest.mark.parametrize(
    "state, busy",
    [("InitialState", False), ("HoldState", False), ("IdleState", False), ("DiscoveryState", True),
     ("DisassembleState", True), ("AnalyzeState", True), ("ExtendedAnalyzeState", True)],
)
def test_is_busy_by_state_name(bn, db_view, state, busy):
    db_view.analysis_state = bn.AnalysisState[state]
    assert adapter.is_busy(db_view) is busy


def test_is_busy_fallbacks(bn, db_view):
    db_view.analysis_state = 5  # a plain number, as an older or newer API might report
    assert adapter.is_busy(db_view) is True
    db_view.analysis_state = 2
    assert adapter.is_busy(db_view) is False
    db_view.analysis_state = "weird"
    assert adapter.is_busy(db_view) is False

    class Broken:
        @property
        def analysis_progress(self):
            raise RuntimeError("analysis is gone")

    assert adapter.is_busy(Broken()) is False


def test_probe(bn, db_view, raw_binary, tmp_path):
    assert adapter.probe(db_view) == ViewStatus(
        closed=False, modified=False, busy=False, database_path=db_view.file.filename, original_path=None,
        name="sample.exe.bndb", can_create_database=True,
    )
    raw_binary.set_comment_at(0, "note")
    raw_binary.analysis_state = bn.AnalysisState.AnalyzeState
    status = adapter.probe(raw_binary)
    assert status.modified and status.busy and status.database_path is None
    assert status.original_path == str(tmp_path / "sample.exe")
    project = bn.FakeBinaryView(b"", file=bn.FakeFileMetadata(str(tmp_path / "p.bin"), project_file=object()))
    assert adapter.probe(project).can_create_database is False
    container = bn.FakeBinaryView(b"", file=bn.FakeFileMetadata(str(tmp_path / "c.bin")))
    container.file.is_container_entry = True
    assert adapter.probe(container).can_create_database is False
    db_view.file.close()
    assert adapter.probe(db_view) == ViewStatus(closed=True, name="sample.exe.bndb")


def test_save_runs_on_the_main_thread(bn, db_view):
    ops = adapter.BinaryViewOps(db_view)
    assert ops.view is db_view
    db_view.set_comment_at(0x10, "saved comment")
    assert ops.save(allow) is SaveResult.SAVED
    (record,) = db_view.file.saves
    assert record == {"kind": "snapshot", "path": db_view.file.filename, "main_thread": True, "ok": True}
    assert bn.main_thread_actions == ["wait"]
    assert not db_view.modified
    with open(db_view.file.filename, "rb") as handle:
        assert b"saved comment" in handle.read()
    assert ops.probe().modified is False


def test_guard_and_modal_dialogs_skip_the_save(bn, qt, db_view):
    ops = adapter.BinaryViewOps(db_view)
    assert ops.save(lambda: False) is SaveResult.SKIPPED
    qt.QApplication.modal_widget = object()
    assert ops.save(allow) is SaveResult.SKIPPED
    assert db_view.file.saves == []


def test_failed_and_raising_saves(bn, db_view):
    ops = adapter.BinaryViewOps(db_view)
    db_view.file.fail_saves = 1
    assert ops.save(allow) is SaveResult.FAILED
    db_view.file.raise_on_save = OSError(28, "No space left on device")
    with pytest.raises(OSError, match="No space left"):
        ops.save(allow)

    def raising_guard():
        raise RuntimeError("guard failed")

    with pytest.raises(RuntimeError, match="guard failed"):
        ops.save(raising_guard)


def test_save_that_never_ran(bn, db_view):
    bn.run_main_thread_actions = False
    with pytest.raises(RuntimeError, match="did not run the save"):
        adapter.BinaryViewOps(db_view).save(allow)


def test_create_database(bn, raw_binary, tmp_path):
    ops = adapter.BinaryViewOps(raw_binary)
    path = str(tmp_path / "sample.exe.bndb")
    assert ops.create_database(path, allow) is SaveResult.SAVED
    assert raw_binary.file.has_database and raw_binary.file.filename == path
    assert ops.probe().database_path == path
    assert raw_binary.file.saves[0]["kind"] == "create" and raw_binary.file.saves[0]["main_thread"]


# ------------------------------------------------------------------------ UI


def test_keys_and_views_from_ui_objects(bn, ui, db_view):
    file = ui.FileContext(db_view.file)
    frame = ui.ViewFrame(db_view, file)
    key = db_view.file.session_id
    assert adapter.key_from_ui(file, frame) == key
    assert adapter.key_from_ui(None, frame) == key
    assert adapter.key_from_ui(file, None) == key
    assert adapter.key_from_ui(None, None) is None
    assert adapter.view_from_ui(file, frame) is db_view
    assert adapter.view_from_ui(file, None) is db_view
    assert adapter.view_from_ui(None, None) is None

    class Broken:
        def getMetadata(self):
            raise RuntimeError("gone")

        def getCurrentBinaryView(self):
            raise RuntimeError("gone")

        def getFileContext(self):
            raise RuntimeError("gone")

        def getCurrentViewFrame(self):
            raise RuntimeError("gone")

    assert adapter.key_from_ui(Broken(), Broken()) is None
    assert adapter.view_from_ui(Broken(), Broken()) is None

    class FrameWithoutView:
        def getCurrentBinaryView(self):
            return None

        def getFileContext(self):
            return file

    assert adapter.key_from_ui(None, FrameWithoutView()) == key
    assert adapter.view_from_ui(Broken(), FrameWithoutView()) is None

    class NoSession:
        session_id = "not a number"

    class OddFile:
        def getMetadata(self):
            return NoSession()

    assert adapter.key_from_ui(OddFile(), None) is None


def test_ui_hooks(bn, ui, db_view):
    calls = []
    hooks = adapter.install_ui_hooks(
        on_open=lambda file, frame: calls.append(("open", file, frame)),
        on_before_close=lambda file, frame: calls.append(("before", file, frame)),
        on_after_close=lambda file, frame: calls.append(("after", file, frame)),
        on_activity=lambda frame: calls.append(("activity", frame)),
    )
    assert hooks is not None and ui.notifications() == [hooks]
    file, frame = ui.simulate_open(db_view)
    ui.simulate_activity(frame)
    assert ui.simulate_before_close(file, frame) == [True]
    ui.simulate_after_close(file, frame)
    assert [call[0] for call in calls] == ["open", "activity", "activity", "before", "after"]
    adapter.uninstall_ui_hooks(hooks)
    assert ui.notifications() == []
    adapter.uninstall_ui_hooks(None)


def test_closing_is_never_blocked_by_a_failing_handler(bn, ui, db_view):
    def explode(*args):
        raise RuntimeError("handler bug")

    hooks = adapter.install_ui_hooks(on_open=explode, on_before_close=explode, on_after_close=explode, on_activity=explode)
    file, frame = ui.simulate_open(db_view)
    assert ui.simulate_before_close(file, frame) == [True]
    ui.simulate_after_close(file, frame)
    errors = bn.logs("error")
    assert len(errors) == 3 and all("Autosave UI handler failed" in text and "handler bug" in text for text in errors)
    adapter.uninstall_ui_hooks(hooks)


def test_ui_hooks_are_not_installed_without_a_ui(bn, ui, monkeypatch):
    handlers = dict(on_open=allow, on_before_close=allow, on_after_close=allow, on_activity=allow)
    bn.set_ui_enabled(False)
    assert adapter.install_ui_hooks(**handlers) is None
    bn.set_ui_enabled(True)
    monkeypatch.setitem(sys.modules, "binaryninjaui", None)
    assert adapter.install_ui_hooks(**handlers) is None
    adapter.uninstall_ui_hooks(object())  # import fails: ignored
    monkeypatch.undo()

    def refuse(notification):
        raise RuntimeError("cannot register")

    monkeypatch.setattr(ui.UIContext, "registerNotification", staticmethod(refuse))
    assert adapter.install_ui_hooks(**handlers) is None
