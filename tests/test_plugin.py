"""End-to-end behaviour of the registered plugin against the fake Binary Ninja API."""

from __future__ import annotations

import json
import os
import sys
import time

import pytest

from autosave.core.config import SETTING_FIELDS, USER_SCOPE_KEYS, AutosaveConfig
from autosave.core.layout import default_backup_dir
from autosave.core.naming import DEFAULT_NAMING, TEMP_PREFIX, NamingTemplate

MENU = "Autosave\\"
COMMANDS = [MENU + "Enable for This File", MENU + "Disable for This File", MENU + "Save and Back Up Now", MENU + "Show Status",
            MENU + "Pause All Files", MENU + "Resume All Files", MENU + "Open Backup Folder", MENU + "Restore a Backup..."]


def controlled(plugin, clock, wall):
    """Swap the plugin's service for one driven by fake clocks (same adapter wiring)."""
    adapter = plugin.adapter
    service = plugin.AutosaveService(
        config_provider=adapter.read_config,
        on_event=adapter.log_event,
        on_notify=adapter.notify_user,
        runner=adapter.run_in_background,
        clock=clock,
        wall_clock=wall,
        threaded=False,
    )
    plugin._SERVICE = service
    return service


def command(bn, name):
    return bn.PluginCommand.find(name)


@pytest.fixture
def db_view(bn, tmp_path):
    return bn.open_database(str(tmp_path / "sample.exe.bndb"))


@pytest.fixture
def binary_view(bn, tmp_path):
    return bn.open_binary(str(tmp_path / "sample.exe"))


def _listing(path):
    folder = default_backup_dir(str(path))
    return sorted(os.listdir(folder)) if os.path.isdir(folder) else []


def backups_of(path):
    """The finished backups: in-flight ``.autosave-*`` temp files (and their SQLite side files) are not backups."""
    return [name for name in _listing(path) if not name.startswith(TEMP_PREFIX)]


def temp_files_of(path):
    """The in-flight temporary files a backup in progress has in the folder."""
    return [name for name in _listing(path) if name.startswith(TEMP_PREFIX)]


# ------------------------------------------------------------- registration


def test_commands_settings_and_hooks_are_registered(bn, ui, load_plugin):
    plugin = load_plugin()
    assert bn.PluginCommand.names() == COMMANDS
    assert all(entry["kind"] == "global" for entry in bn.PluginCommand.registered)
    assert all(entry["description"] for entry in bn.PluginCommand.registered)
    assert bn.Settings.groups == {"autosave": "Autosave"}
    assert list(bn.Settings.schema) == [key for key, _ in plugin.SETTINGS]
    assert len(ui.notifications()) == 1
    assert plugin.sessions_allowed()
    assert not bn.logs("warn")


def test_settings_schema_matches_the_core(bn, load_plugin):
    load_plugin()
    defaults = AutosaveConfig()
    kinds = {"bool": "boolean", "int": "number", "str": "string", "naming": "string"}
    assert {f"autosave.{item.key}" for item in SETTING_FIELDS} == set(bn.Settings.schema)
    # Every setting is the user's: Binary Ninja copies a setting without this "ignore" into each file's
    # resource scope when the file is first opened, and a user-scope change then no longer reaches it.
    assert USER_SCOPE_KEYS == {"enabled", "intervalSeconds", "maxDeferSeconds", "createDatabase", "trimSnapshots",
                               "backupsEnabled", "baselineBackup", "backupDirectory", "backupNaming", "maxBackups",
                               "keepHourly", "keepDaily", "maxBackupSizeMiB", "thoroughCheck"}
    assert USER_SCOPE_KEYS == {item.key for item in SETTING_FIELDS}
    for item in SETTING_FIELDS:
        schema = bn.Settings.schema[f"autosave.{item.key}"]
        assert schema["type"] == kinds[item.kind]
        assert schema["default"] == getattr(defaults, item.attribute)
        # User settings only (never from a project or a database).
        assert schema["ignore"] == ["SettingsProjectScope", "SettingsResourceScope"], item.key
        assert "resource scope" not in schema["description"].lower(), item.key
        assert schema["title"] and schema["description"]
        if item.kind == "int":
            assert (schema["minValue"], schema["maxValue"]) == (item.minimum, item.maximum)
    assert bn.Settings.schema["autosave.backupDirectory"]["uiSelectionAction"] == "directory"


def test_registering_twice_is_a_no_op(bn, ui, load_plugin):
    plugin = load_plugin()
    service = plugin._SERVICE
    assert plugin.register() is False and plugin.register(threaded=False) is False
    assert bn.PluginCommand.names() == COMMANDS and len(ui.notifications()) == 1
    assert plugin._SERVICE is service


def test_failed_setting_registration_is_reported(bn, load_plugin):
    settings = bn.Settings()
    settings.register_group("autosave", "Autosave")
    settings.register_setting("autosave.enabled", json.dumps({"title": "x", "type": "boolean", "description": "x"}))
    load_plugin()
    assert bn.logs("warn") == ["Autosave could not register the setting autosave.enabled."]


# ---------------------------------------------------------------- lifecycle


def test_files_opened_in_the_ui_are_autosaved_and_backed_up(bn, ui, load_plugin, clock, wall, db_view, database_content):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    file, frame = ui.simulate_open(db_view)
    key = db_view.file.session_id
    assert service.is_automatic(key)
    assert service.run_once() == 0  # no changes, nothing to do
    db_view.set_comment_at(0x10, "decrypt_config")
    service.run_once()
    assert service.status(key).state == "waiting"
    clock.advance(299)
    assert service.run_once() == 0
    clock.advance(1)
    assert service.run_once() == 1
    (record,) = db_view.file.saves
    assert record["kind"] == "snapshot" and record["main_thread"] and record["ok"]
    with open(db_view.file.filename, "rb") as handle:
        saved = handle.read()
    assert b"decrypt_config" in saved and not db_view.modified
    # The first autosave of a session backs the database up as it was first (the
    # baseline), then backs up what it saved; the second name is 1 ms later.
    template = NamingTemplate(DEFAULT_NAMING)
    baseline = template.render("sample.exe", ".bndb", wall.now)
    expected = template.render_millis("sample.exe", ".bndb", round(wall.now * 1000) + 1)
    assert backups_of(db_view.file.filename) == [baseline, expected]
    folder = default_backup_dir(db_view.file.filename)
    after = database_content(os.path.join(folder, expected))
    assert after == database_content(db_view.file.filename)
    before = database_content(os.path.join(folder, baseline))
    assert before != after and "decrypt_config" not in "".join(before)
    assert [task.progress_history[0] for task in bn.BackgroundTaskThread.started] == ["Autosave: saving sample.exe.bndb"]
    assert ("info", "Autosave", "Autosave saved sample.exe.bndb.") in bn.log_messages
    assert bn.logs("info", "Autosave backed up sample.exe.bndb before its first autosave: ")
    # Closing the file ends autosaving for it.
    assert ui.simulate_before_close(file, frame) == [True]
    assert service.status(key).suspended == "closing"
    ui.simulate_after_close(file, frame)
    assert not service.contains(key)


def test_discarded_changes_are_not_saved_when_a_file_closes(bn, ui, load_plugin, clock, wall, db_view):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    file, frame = ui.simulate_open(db_view)
    db_view.set_comment_at(0x20, "experiment")
    service.run_once()
    clock.advance(299)
    ui.simulate_before_close(file, frame)  # "Save changes?" -> the user picks "Discard"
    clock.advance(10)
    assert service.run_once() == 0  # the save fell due while closing: not done
    ui.simulate_after_close(file, frame)
    clock.advance(10_000)
    service.run_once()
    assert db_view.file.saves == [] and backups_of(db_view.file.filename) == []


def test_a_cancelled_close_resumes_autosaving(bn, ui, load_plugin, clock, wall, db_view):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    file, frame = ui.simulate_open(db_view)
    key = db_view.file.session_id
    ui.simulate_before_close(file, frame)
    assert service.status(key).suspended == "closing"
    ui.simulate_activity(frame)  # the user keeps working in the file
    assert service.status(key).suspended is None
    db_view.set_comment_at(0x30, "still here")
    service.run_once()
    clock.advance(300)
    assert service.run_once() == 1


def test_activity_without_suspended_files_is_cheap(bn, ui, load_plugin, clock, wall, db_view, monkeypatch):
    plugin = load_plugin()
    controlled(plugin, clock, wall)
    file, frame = ui.simulate_open(db_view)

    def must_not_be_called(*args):
        raise AssertionError("key lookup on every navigation")

    monkeypatch.setattr(plugin.adapter, "key_from_ui", must_not_be_called)
    ui.simulate_activity(frame)
    assert not bn.logs("error")


def test_closing_an_unidentifiable_file_pauses_everything(bn, ui, load_plugin, clock, wall, db_view, tmp_path):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    other = bn.open_database(str(tmp_path / "other.bndb"))
    ui.simulate_open(db_view)
    ui.simulate_open(other)

    class Unknown:
        def getMetadata(self):
            raise RuntimeError("no metadata")

    for notification in ui.notifications():
        assert notification.OnBeforeCloseFile(None, Unknown(), None) is True
        notification.OnAfterCloseFile(None, Unknown(), None)
    assert all(status.suspended == "closing" for status in service.statuses())
    assert len(service) == 2
    clock.advance(120)
    service.run_once()  # nothing closed after all: they resume
    assert all(status.suspended is None for status in service.statuses())


def test_auto_start_can_be_turned_off(bn, ui, load_plugin, clock, wall, db_view):
    plugin = load_plugin()
    bn.Settings().set_bool("autosave.enabled", False)
    service = controlled(plugin, clock, wall)
    assert service.config.auto_start is False
    ui.simulate_open(db_view)
    assert len(service) == 0


def test_settings_changed_while_nothing_runs_are_honoured(bn, ui, load_plugin, clock, wall, db_view, tmp_path):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    assert service.config.auto_start is True
    bn.Settings().set_bool("autosave.enabled", False)  # no worker pass has run since
    ui.simulate_open(db_view)
    assert len(service) == 0
    bn.Settings().set_bool("autosave.enabled", True)
    bn.Settings().set_integer("autosave.intervalSeconds", 45)
    ui.simulate_open(bn.open_database(str(tmp_path / "second.bndb")))
    assert len(service) == 1
    command(bn, COMMANDS[0])["action"](db_view)
    assert bn.logs("info", "Autosave enabled for sample.exe.bndb: unsaved changes are saved 45 s after the first change.")


def test_opening_a_frame_without_a_view_is_ignored(bn, ui, load_plugin, clock, wall):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    for notification in ui.notifications():
        notification.OnAfterOpenFile(None, None, None)
    assert len(service) == 0 and not bn.logs("error")


def test_modal_dialogs_postpone_saving(bn, ui, qt, load_plugin, clock, wall, db_view):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    ui.simulate_open(db_view)
    db_view.set_comment_at(0x40, "x")
    service.run_once()
    clock.advance(300)
    qt.QApplication.modal_widget = object()
    assert service.run_once() == 1  # attempted ...
    assert db_view.file.saves == []  # ... but skipped while the dialog is open
    qt.QApplication.modal_widget = None
    clock.advance(15)
    assert service.run_once() == 1
    assert len(db_view.file.saves) == 1


def test_running_analysis_postpones_saving(bn, ui, load_plugin, clock, wall, db_view):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    ui.simulate_open(db_view)
    db_view.set_comment_at(0x50, "x")
    db_view.analysis_state = bn.AnalysisState.AnalyzeState
    service.run_once()
    clock.advance(300)
    assert service.run_once() == 0
    assert bn.logs("info", "postponed saving sample.exe.bndb while analysis is running")
    db_view.analysis_state = bn.AnalysisState.IdleState
    clock.advance(15)
    assert service.run_once() == 1


def test_files_without_a_database(bn, ui, load_plugin, clock, wall, binary_view):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    ui.simulate_open(binary_view)
    binary_view.write(0, b"\xcc")
    service.run_once()
    service.run_once()
    assert len(bn.logs("info", "sample.exe has no database yet")) == 1
    command(bn, MENU + "Save and Back Up Now")["action"](binary_view)
    # Refused at once, in a message box (the log pane is often hidden), with no
    # "saving" claim first.
    (box,) = bn.message_boxes
    assert box["text"].startswith("sample.exe has no database yet") and box["icon"] == bn.MessageBoxIcon.WarningIcon
    assert not bn.logs("info", "Saving")
    service.run_once()
    assert binary_view.file.saves == []


def test_missing_databases_can_be_created(bn, ui, load_plugin, clock, wall, binary_view):
    plugin = load_plugin()
    bn.Settings().set_bool("autosave.createDatabase", True)
    service = controlled(plugin, clock, wall)
    ui.simulate_open(binary_view)
    binary_view.write(0, b"\xcc")
    service.run_once()
    clock.advance(300)
    assert service.run_once() == 1
    created = binary_view.file.original_filename + ".bndb"
    assert binary_view.file.has_database and binary_view.file.filename == created
    assert os.path.isfile(created) and len(backups_of(created)) == 1
    assert bn.logs("info", f"Autosave created the database {created} for sample.exe.")


def test_existing_databases_are_never_overwritten(bn, ui, load_plugin, clock, wall, binary_view):
    plugin = load_plugin()
    existing = binary_view.file.filename + ".bndb"
    with open(existing, "wb") as handle:
        handle.write(b"another session's database")
    bn.Settings().set_bool("autosave.createDatabase", True)
    service = controlled(plugin, clock, wall)
    ui.simulate_open(binary_view)
    binary_view.write(0, b"\xcc")
    for _ in range(3):
        service.run_once()
        clock.advance(1000)
    assert binary_view.file.saves == []
    with open(existing, "rb") as handle:
        assert handle.read() == b"another session's database"
    assert len(bn.logs("warn", "already exists and is never overwritten")) == 1


def test_save_failures_are_logged_and_retried(bn, ui, load_plugin, clock, wall, db_view):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    ui.simulate_open(db_view)
    db_view.set_comment_at(0x60, "x")
    db_view.file.fail_saves = 1
    service.run_once()
    clock.advance(300)
    service.run_once()
    assert bn.logs("error", "Autosave could not save sample.exe.bndb. Retrying in 30 s.")
    clock.advance(30)
    assert service.run_once() == 1
    assert [record["ok"] for record in db_view.file.saves] == [False, True]


def test_settings_changes_apply_to_open_files(bn, ui, load_plugin, clock, wall, db_view):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    ui.simulate_open(db_view)
    db_view.set_comment_at(0x70, "x")
    service.run_once()
    bn.Settings().set_integer("autosave.intervalSeconds", 60)
    clock.advance(10)
    service.run_once()
    assert service.config.interval == 60
    clock.advance(50)
    assert service.run_once() == 1


def test_backup_settings(bn, ui, load_plugin, clock, wall, db_view, tmp_path):
    plugin = load_plugin()
    settings = bn.Settings()
    settings.set_string("autosave.backupDirectory", str(tmp_path / "vault"))
    settings.set_string("autosave.backupNaming", "{stem}-{timestamp}{ext}")
    settings.set_integer("autosave.maxBackups", 2)
    service = controlled(plugin, clock, wall)
    file, frame = ui.simulate_open(db_view)
    for _ in range(3):
        command(bn, MENU + "Save and Back Up Now")["action"](db_view)
        wall.advance(60)
        service.run_once()
    (folder,) = os.listdir(tmp_path / "vault")
    assert folder.startswith("sample.exe.bndb-")
    names = sorted(os.listdir(tmp_path / "vault" / folder))
    assert len(names) == 2 and all(name.startswith("sample.exe-") and name.endswith(".bndb") for name in names)


# ----------------------------------------------------------------- commands


def test_enable_and_disable_commands(bn, ui, load_plugin, clock, wall, db_view):
    plugin = load_plugin()
    bn.Settings().set_bool("autosave.enabled", False)
    service = controlled(plugin, clock, wall)
    enable, disable = command(bn, COMMANDS[0]), command(bn, COMMANDS[1])
    raw = db_view.file.raw
    assert enable["is_valid"](raw) is True and disable["is_valid"](raw) is False
    enable["action"](raw)  # the Raw view stands for its file
    key = db_view.file.session_id
    assert service.is_automatic(key)
    assert bn.logs("info", "Autosave enabled for sample.exe.bndb: unsaved changes are saved 5 min after the first change.")
    assert bn.message_boxes == []  # it has a database: nothing to warn about
    assert enable["is_valid"](db_view) is False and disable["is_valid"](db_view) is True
    enable["action"](db_view)
    assert bn.logs("info", "Autosave is already enabled for sample.exe.bndb.")
    disable["action"](db_view)
    assert not service.contains(key) and bn.logs("info", "Autosave disabled for sample.exe.bndb until it is closed.")
    assert service.opted_out(key)
    disable["action"](db_view)
    assert bn.logs("info", "Autosave was not enabled for sample.exe.bndb.")


def test_save_now_without_autosave(bn, load_plugin, clock, wall, db_view):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    save_now = command(bn, COMMANDS[2])
    assert save_now["is_valid"](db_view) is True
    save_now["action"](db_view)
    assert bn.logs("info", "Autosave: Saving and backing up sample.exe.bndb...")
    assert bn.message_boxes == []  # nothing has happened yet
    assert service.run_once() == 1
    # The baseline (the database before this first save) and the saved state.
    assert len(db_view.file.saves) == 1 and len(backups_of(db_view.file.filename)) == 2
    assert len(service) == 0  # a one-off save leaves nothing running
    (box,) = bn.message_boxes  # the outcome is shown, since the user asked for it
    assert box["text"].startswith("Autosave saved sample.exe.bndb and backed it up to ")
    assert box["icon"] == bn.MessageBoxIcon.InformationIcon


def test_show_status(bn, ui, load_plugin, clock, wall, db_view):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    show = command(bn, COMMANDS[3])
    assert show["is_valid"] is None
    show["action"](db_view)
    assert bn.reports[-1]["title"] == "Autosave Status"
    assert "Autosave is not active for any open file." in bn.reports[-1]["contents"]
    ui.simulate_open(db_view)
    db_view.set_comment_at(0x80, "x")
    service.run_once()
    show["action"](db_view)
    report = bn.reports[-1]
    assert report["kind"] == "markdown"
    assert "| sample\\.exe\\.bndb | save scheduled | in 5 min | never | 0 made, 0 kept |" in report["contents"]
    assert "sample.exe.bndb\n  Status: save scheduled\n" in report["plaintext"]


def test_commands_and_validity_checks_never_raise(bn, load_plugin):
    load_plugin()
    for name in COMMANDS:
        entry = command(bn, name)
        if entry["is_valid"] is not None:
            assert entry["is_valid"](object()) is False
            assert entry["is_valid"](None) is False
        entry["action"](object())
    errors = bn.logs("error")
    # Every command that works on the current file reports the broken view; Show
    # Status, Pause All Files and Resume All Files do not need one.
    assert len(errors) == 5 and all("failed:" in text for text in errors)


def test_unregistered_plugin_commands_report_the_problem(bn, load_plugin, db_view):
    plugin = load_plugin(register=False)
    with pytest.raises(plugin._Unavailable):
        plugin.service()
    assert not plugin.sessions_allowed()
    for function in (plugin.enable_for_file, plugin.save_now, plugin.show_status, plugin.disable_for_file):
        function(db_view)
    assert bn.logs("error") == ["Autosave is unavailable: it could not subscribe to the file open and close "
                                "notifications of the user interface.", "Autosave is unavailable: it could not "
                                "subscribe to the file open and close notifications of the user interface.",
                                "Autosave is not registered.", "Autosave is not registered."]


# ------------------------------------------------------- headless and no hooks


def test_headless_sessions_save_without_main_thread_dispatch(bn, load_plugin, clock, wall, db_view):
    bn.set_ui_enabled(False)
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    assert plugin._UI_HOOKS is None and plugin.sessions_allowed()
    command(bn, COMMANDS[0])["action"](db_view)
    db_view.set_comment_at(0x90, "x")
    service.run_once()
    clock.advance(300)
    assert service.run_once() == 1
    assert bn.main_thread_actions == []
    assert db_view.file.saves[0]["main_thread"] is False and db_view.file.saves[0]["ok"]
    db_view.file.close()
    service.run_once()  # a closed file ends its session
    assert len(service) == 0


def test_without_close_notifications_autosave_stays_off(bn, load_plugin, monkeypatch, db_view):
    monkeypatch.setitem(sys.modules, "binaryninjaui", None)
    plugin = load_plugin()
    assert plugin._UI_HOOKS is None and not plugin.sessions_allowed()
    assert bn.logs("warn")[0].startswith("Autosave could not subscribe to the file open and close notifications")
    assert command(bn, COMMANDS[0])["is_valid"](db_view) is False
    assert command(bn, COMMANDS[2])["is_valid"](db_view) is False
    command(bn, COMMANDS[0])["action"](db_view)
    command(bn, COMMANDS[2])["action"](db_view)
    assert len(bn.logs("error", "Autosave is unavailable")) == 2
    assert len(plugin.service()) == 0


def test_the_real_worker_thread(bn, load_plugin, db_view):
    plugin = load_plugin(threaded=True)
    command(bn, COMMANDS[2])["action"](db_view)
    deadline = time.monotonic() + 10
    # Wait for the worker to go quiet: two finished backups and no temp file of one still being written.
    # (A listing taken mid-backup also holds the next backup's .autosave-*.tmp and its -journal.)
    while time.monotonic() < deadline and not (
        db_view.file.saves and db_view.file.saves[0]["ok"] and len(backups_of(db_view.file.filename)) == 2
        and not temp_files_of(db_view.file.filename)
    ):
        time.sleep(0.01)
    assert db_view.file.saves and db_view.file.saves[0]["ok"]
    assert len(backups_of(db_view.file.filename)) == 2  # the baseline and the saved state
    assert temp_files_of(db_view.file.filename) == []  # nothing left behind once the worker is done
    assert plugin.service().running
