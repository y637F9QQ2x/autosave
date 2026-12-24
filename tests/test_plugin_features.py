"""End-to-end: backups of manual saves, pausing, Start Automatically, per-file
opt-outs, recovery commands, clearer feedback and the status report."""

from __future__ import annotations

import os
import pathlib
import sqlite3

import pytest

from autosave.core.layout import PROJECT_BACKUP_SUFFIX, default_backup_dir

MENU = "Autosave\\"


def controlled(plugin, clock, wall):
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


def run(bn, name, view):
    bn.PluginCommand.find(MENU + name)["action"](view)


def valid(bn, name, view):
    return bn.PluginCommand.find(MENU + name)["is_valid"](view)


def backups_of(path):
    folder = default_backup_dir(str(path))
    return sorted(os.listdir(folder)) if os.path.isdir(folder) else []


def text_of(path):
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return b"".join(row[0] for row in connection.execute("SELECT data FROM snapshot")).decode()
    finally:
        connection.close()


@pytest.fixture
def db_view(bn, tmp_path):
    return bn.open_database(str(tmp_path / "sample.exe.bndb"))


@pytest.fixture
def binary_view(bn, tmp_path):
    return bn.open_binary(str(tmp_path / "sample.exe"))


# --------------------------------------------------------------- manual saves


def test_file_save_makes_a_backup(bn, ui, load_plugin, clock, wall, db_view):
    """The critical gap: users who save with Ctrl+S used to get no backups at all."""
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    file, frame = ui.simulate_open(db_view)
    service.run_once()
    db_view.set_comment_at(0x10, "renamed by hand")
    ui.simulate_save(file, frame)  # File > Save before the autosave falls due
    assert service.run_once() == 1
    (name,) = backups_of(db_view.file.filename)
    backup = os.path.join(default_backup_dir(db_view.file.filename), name)
    assert "renamed by hand" in text_of(backup)
    assert bn.logs("info", "(it was saved outside Autosave)")
    for _ in range(3):
        assert service.run_once() == 0  # one backup per save, not one per poll
    assert len(db_view.file.saves) == 1  # Autosave did not save it again


def test_scripted_saves_are_noticed_too(bn, ui, load_plugin, clock, wall, db_view):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    ui.simulate_open(db_view)
    service.run_once()
    db_view.set_comment_at(0x20, "saved by a script")
    db_view.file.save_auto_snapshot()  # no UI notification
    service.run_once()  # sees the change
    assert service.run_once() == 1  # stable: backed up
    assert "saved by a script" in text_of(os.path.join(default_backup_dir(db_view.file.filename),
                                                       backups_of(db_view.file.filename)[0]))


def test_saving_a_file_that_is_not_autosaved_makes_no_backup(bn, ui, load_plugin, clock, wall, db_view):
    plugin = load_plugin()
    bn.Settings().set_bool("autosave.enabled", False)
    service = controlled(plugin, clock, wall)
    file, frame = ui.simulate_open(db_view)
    ui.simulate_save(file, frame)
    service.run_once()
    assert backups_of(db_view.file.filename) == []
    for notification in ui.notifications():
        notification.OnAfterSaveFile(None, object(), None)  # unidentifiable: ignored
    assert not bn.logs("error")


# ------------------------------------------------------------------- pausing


def test_pause_and_resume_all_files(bn, ui, load_plugin, clock, wall, db_view):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    ui.simulate_open(db_view)
    assert valid(bn, "Pause All Files", db_view) and not valid(bn, "Resume All Files", db_view)
    run(bn, "Pause All Files", db_view)
    assert bn.logs("info", "Autosave paused (1 open file): nothing is saved or backed up automatically")
    assert not valid(bn, "Pause All Files", db_view) and valid(bn, "Resume All Files", db_view)
    db_view.set_comment_at(0x30, "experiment")
    service.run_once()
    clock.advance(10_000)
    assert service.run_once() == 0 and db_view.file.saves == []
    run(bn, "Show Status", db_view)
    assert "paused \\(Pause All Files\\)" in bn.reports[-1]["contents"]
    assert "All files are paused" in bn.reports[-1]["contents"]
    run(bn, "Resume All Files", db_view)
    assert bn.logs("info", "Autosave resumed (1 open file).")
    service.run_once()
    clock.advance(300)
    assert service.run_once() == 1 and len(db_view.file.saves) == 1


# -------------------------------------------------------- Start Automatically


def test_turning_start_automatically_off_stops_open_files(bn, ui, load_plugin, clock, wall, db_view, tmp_path):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    ui.simulate_open(db_view)
    chosen = bn.open_database(str(tmp_path / "chosen.bndb"))
    ui.simulate_open(chosen)
    run(bn, "Enable for This File", chosen)  # explicitly enabled as well
    bn.Settings().set_bool("autosave.enabled", False)
    clock.advance(10)
    service.run_once()
    assert not service.contains(db_view.file.session_id)
    assert service.contains(chosen.file.session_id)
    assert bn.logs("info", "Autosave stopped for sample.exe.bndb: Start Automatically was turned off.")
    db_view.set_comment_at(0x40, "x")
    clock.advance(10_000)
    service.run_once()
    assert db_view.file.saves == []


def test_turning_start_automatically_on_picks_up_open_files(bn, ui, load_plugin, clock, wall, db_view):
    plugin = load_plugin()
    bn.Settings().set_bool("autosave.enabled", False)
    service = controlled(plugin, clock, wall)
    file, frame = ui.simulate_open(db_view)
    assert len(service) == 0
    bn.Settings().set_bool("autosave.enabled", True)
    clock.advance(10)
    service.run_once()
    assert service.adopting
    ui.simulate_activity(frame)  # the user works in the open file
    assert service.is_automatic(db_view.file.session_id)


def test_files_disabled_by_hand_are_not_picked_up_again(bn, ui, load_plugin, clock, wall, db_view):
    plugin = load_plugin()
    bn.Settings().set_bool("autosave.enabled", False)
    service = controlled(plugin, clock, wall)
    file, frame = ui.simulate_open(db_view)
    run(bn, "Enable for This File", db_view)
    run(bn, "Disable for This File", db_view)
    bn.Settings().set_bool("autosave.enabled", True)
    clock.advance(10)
    service.run_once()
    ui.simulate_activity(frame)
    assert not service.contains(db_view.file.session_id)
    run(bn, "Show Status", db_view)
    assert "Disable for This File was used" in bn.reports[-1]["contents"]
    ui.simulate_after_close(file, frame)
    assert not service.opted_out(db_view.file.session_id)


def test_a_file_can_opt_out_with_its_own_state(bn, ui, load_plugin, clock, wall, db_view, tmp_path):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    # A setting can no longer be stored for one file; the file's own state (what Disable for This
    # File stores when the user keeps it off for later openings) opts it out instead.
    assert not bn.Settings().set_bool("autosave.enabled", False, db_view, bn.SettingsScope.SettingsResourceScope)
    db_view.store_metadata("autosave.state", '{"neverAutosave": true, "version": 1}')
    ui.simulate_open(db_view)
    assert len(service) == 0
    other = bn.open_database(str(tmp_path / "other.bndb"))
    ui.simulate_open(other)
    assert service.is_automatic(other.file.session_id)
    run(bn, "Show Status", db_view)
    assert "Disable for This File was used, and kept for later openings" in bn.reports[-1]["contents"]


def test_per_file_save_delay_is_ignored(bn, ui, load_plugin, clock, wall, db_view):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    scope = bn.SettingsScope.SettingsResourceScope
    assert not bn.Settings().set_integer("autosave.intervalSeconds", 1200, db_view, scope)  # refused
    bn.Settings.resource_values[(db_view.file.session_id, "autosave.intervalSeconds")] = 1200  # a database carries it
    ui.simulate_open(db_view)
    db_view.set_comment_at(0x50, "x")
    service.run_once()
    assert service.status(db_view.file.session_id).seconds_until_save == 300  # the user's setting
    run(bn, "Enable for This File", db_view)
    assert bn.logs("info", "Autosave is already enabled for sample.exe.bndb.")


def test_trim_snapshots_reaches_binary_ninja(bn, ui, load_plugin, clock, wall, db_view):
    plugin = load_plugin()
    bn.Settings().set_bool("autosave.trimSnapshots", True)
    service = controlled(plugin, clock, wall)
    ui.simulate_open(db_view)
    run(bn, "Save and Back Up Now", db_view)
    service.run_once()
    assert db_view.file.save_settings[-1].is_option_set(bn.SaveOption.TrimSnapshots)
    assert db_view.file.progress_reports  # progress was reported while saving


# ------------------------------------------------------------------ feedback


def test_enabling_a_file_without_a_database_warns(bn, ui, load_plugin, clock, wall, binary_view, tmp_path):
    plugin = load_plugin()
    controlled(plugin, clock, wall)
    run(bn, "Enable for This File", binary_view)
    assert bn.logs("info", "Autosave enabled for sample.exe")
    (box,) = bn.message_boxes
    assert box["text"].startswith("Autosave is enabled for sample.exe, but it cannot save it yet.")
    assert "Save it once (File > Save)" in box["text"] and box["icon"] == bn.MessageBoxIcon.WarningIcon
    bn.Settings().set_bool("autosave.createDatabase", True)
    with open(binary_view.file.filename + ".bndb", "wb") as handle:
        handle.write(b"taken")
    run(bn, "Save and Back Up Now", binary_view)
    assert "already exists and is never overwritten" in bn.message_boxes[-1]["text"]
    project = bn.FakeBinaryView(b"", file=bn.FakeFileMetadata(str(tmp_path / "p.bin"), project_file=object()),
                                view_type="PE")
    run(bn, "Save and Back Up Now", project)
    assert "belongs to a project" in bn.message_boxes[-1]["text"]


def test_save_now_says_when_backups_are_off(bn, ui, load_plugin, clock, wall, db_view):
    plugin = load_plugin()
    bn.Settings().set_bool("autosave.backupsEnabled", False)
    service = controlled(plugin, clock, wall)
    run(bn, "Save and Back Up Now", db_view)
    assert bn.logs("info", "Autosave: Saving (backups are turned off) sample.exe.bndb...")
    service.run_once()
    assert bn.message_boxes[-1]["text"] == (
        "Autosave saved sample.exe.bndb. No backup was made: Keep Rolling Backups is turned off.")
    assert backups_of(db_view.file.filename) == []


def test_save_now_failures_are_shown(bn, ui, load_plugin, clock, wall, db_view):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    db_view.file.fail_saves = 1
    run(bn, "Save and Back Up Now", db_view)
    service.run_once()
    box = bn.message_boxes[-1]
    assert box["text"] == "Autosave could not save sample.exe.bndb." and box["icon"] == bn.MessageBoxIcon.ErrorIcon


# --------------------------------------------------------------- status report


def test_status_report_explains_everything(bn, ui, load_plugin, clock, wall, db_view, binary_view, monkeypatch):
    plugin = load_plugin()
    bn.Settings().set_bool("autosave.backupsEnabled", False)
    service = controlled(plugin, clock, wall)
    ui.simulate_open(db_view)
    service.run_once()
    run(bn, "Show Status", binary_view)
    report = bn.reports[-1]
    contents = report["contents"]
    assert "Keep Rolling Backups is off: no backups are made." in contents
    assert "Backups kept per database: the newest 10 backups, one per hour for 24 hours and one per day for 7 days" in contents
    assert "| sample\\.exe | not autosaved | \\- | \\- | \\- |" in contents  # the current file is listed too
    assert "* Not autosaved: sample\\.exe has no database yet" in contents
    assert "turned off" in contents and "Backups on disk: none yet" in contents
    assert "  Why: sample.exe has no database yet" in report["plaintext"]
    bn.Settings().set_bool("autosave.enabled", False)
    run(bn, "Show Status", db_view)
    assert "Start Automatically is off: files are autosaved only after" in bn.reports[-1]["contents"]


def test_status_report_without_ui_notifications(bn, load_plugin, monkeypatch, db_view):
    import sys

    monkeypatch.setitem(sys.modules, "binaryninjaui", None)
    plugin = load_plugin()
    run(bn, "Show Status", db_view)
    contents = bn.reports[-1]["contents"]
    assert "Autosave is off in this session: it could not subscribe" in contents
    assert "Autosave is off in this session \\(see above\\)" in contents
    assert plugin is not None


def test_status_report_reasons_for_files_that_are_not_autosaved(bn, load_plugin, clock, wall, db_view, monkeypatch):
    plugin = load_plugin()
    controlled(plugin, clock, wall)
    run(bn, "Show Status", db_view)
    assert "It was opened before Autosave was ready" in bn.reports[-1]["contents"]
    bn.set_ui_enabled(False)
    run(bn, "Show Status", db_view)
    assert "Only files opened in the user interface are autosaved automatically" in bn.reports[-1]["contents"]
    run(bn, "Show Status", object())  # a broken view: the report still appears
    assert len(bn.reports) == 3


def test_status_report_lists_backups_on_disk(bn, ui, load_plugin, clock, wall, db_view):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    ui.simulate_open(db_view)
    run(bn, "Save and Back Up Now", db_view)
    service.run_once()
    wall.advance(120)
    run(bn, "Show Status", db_view)
    contents = bn.reports[-1]["contents"]
    assert "| 2 made, 2 kept |" in contents  # the baseline and the saved state
    assert "* Backups on disk: 2 \\(" in contents
    assert "* Backup from before the first autosave: " in contents
    assert " ago \\(" in contents  # relative, local times


# ------------------------------------------------------------------ recovery


def test_open_backup_folder(bn, ui, load_plugin, clock, wall, db_view, binary_view):
    from PySide6 import QtGui

    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    assert not valid(bn, "Open Backup Folder", binary_view) and valid(bn, "Open Backup Folder", db_view)
    run(bn, "Open Backup Folder", binary_view)
    assert bn.message_boxes[-1]["text"] == "sample.exe has no database yet, so there are no backups of it."
    run(bn, "Open Backup Folder", db_view)
    folder = default_backup_dir(db_view.file.filename)
    assert bn.message_boxes[-1]["text"] == f"There are no backups of sample.exe.bndb yet. They will be kept in:\n\n{folder}"
    run(bn, "Save and Back Up Now", db_view)
    service.run_once()
    count = len(bn.message_boxes)
    run(bn, "Open Backup Folder", db_view)
    assert QtGui.QDesktopServices.opened[-1].local_path == folder and len(bn.message_boxes) == count
    QtGui.QDesktopServices.succeed = False
    run(bn, "Open Backup Folder", db_view)
    assert bn.message_boxes[-1]["text"] == f"The backups of sample.exe.bndb are in:\n\n{folder}"


def test_restore_a_backup(bn, ui, load_plugin, clock, wall, db_view, tmp_path):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    db_view.set_comment_at(0x10, "first version")
    run(bn, "Save and Back Up Now", db_view)
    service.run_once()
    db_view.set_comment_at(0x10, "second version")
    wall.advance(3600)
    run(bn, "Save and Back Up Now", db_view)
    service.run_once()
    wall.advance(60)
    target = tmp_path / "restored"
    bn.queue_answers("get_choice_input", 1)  # the older of the two saved versions
    bn.queue_answers("get_save_filename_input", str(target))
    bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton)
    run(bn, "Restore a Backup...", db_view)
    name, args = bn.interaction_calls[0]
    assert name == "get_choice_input" and args[1] == "Restore a Backup"
    newest, older, baseline = args[2]
    assert newest.endswith("(1 min ago), 8.0 KiB")  # local time, age and size
    # The baseline and the first save were made within the same second: their file
    # names tell them apart.
    assert older.startswith(baseline.split(" - ")[0]) and " - sample.exe.20270115T080000.001Z.bndb" in older
    assert baseline.endswith("(1 h 1 min ago), 8.0 KiB - sample.exe.20270115T080000.000Z.bndb")
    save_call = bn.interaction_calls[1]
    # A Qt name filter, as the real API expects (a bare "bndb" matches only files named "bndb").
    assert save_call[0] == "get_save_filename_input"
    assert save_call[1][1] == "Binary Ninja Database (*.bndb);;All Files (*)"
    assert "(*.bndb)" in save_call[1][1].split(";;")[0]
    assert os.path.basename(save_call[1][2]).startswith("sample.exe.restored-")
    assert os.path.dirname(save_call[1][2]) == str(tmp_path)  # next to the database
    restored = str(target) + ".bndb"
    assert "first version" in text_of(restored) and "second version" not in text_of(restored)
    assert "second version" in text_of(db_view.file.filename)  # the open database is untouched
    box = bn.message_boxes[-1]
    assert box["text"].startswith("The backup of sample.exe.bndb from ") and box["text"].endswith("Open it now?")
    assert box["buttons"] == bn.MessageBoxButtonSet.YesNoButtonSet
    assert ui.UIContext.opened == [restored]


def test_restore_a_backup_can_be_abandoned_at_every_step(bn, ui, load_plugin, clock, wall, db_view, binary_view):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    run(bn, "Restore a Backup...", binary_view)
    assert bn.message_boxes[-1]["text"] == "sample.exe has no database yet, so there are no backups of it."
    run(bn, "Restore a Backup...", db_view)
    assert bn.message_boxes[-1]["text"].startswith("No backups of sample.exe.bndb were found in:")
    run(bn, "Save and Back Up Now", db_view)
    service.run_once()
    boxes = len(bn.message_boxes)
    run(bn, "Restore a Backup...", db_view)  # the choice is cancelled
    bn.queue_answers("get_choice_input", 0)
    run(bn, "Restore a Backup...", db_view)  # the file name is cancelled
    bn.queue_answers("get_choice_input", 7)
    run(bn, "Restore a Backup...", db_view)  # an index that does not exist
    # Only the listing of the backups ran (in the background) since the save.
    started = [task.progress_history[0] for task in bn.BackgroundTaskThread.started]
    assert len(bn.message_boxes) == boxes and [text for text in started if not text.startswith("Autosave: listing")][
        -1].startswith("Autosave: saving")
    assert started[-3:] == ["Autosave: listing the backups of sample.exe.bndb"] * 3
    bn.queue_answers("get_choice_input", 0)
    bn.queue_answers("get_save_filename_input", db_view.file.filename)
    run(bn, "Restore a Backup...", db_view)
    assert "never replaces the open database" in bn.message_boxes[-1]["text"]


def test_restore_failures_and_declining_to_open(bn, ui, load_plugin, clock, wall, db_view, tmp_path, monkeypatch):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    run(bn, "Save and Back Up Now", db_view)
    service.run_once()
    bn.queue_answers("get_choice_input", 0)
    bn.queue_answers("get_save_filename_input", str(tmp_path / "copy.bndb").encode())
    bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.NoButton)
    run(bn, "Restore a Backup...", db_view)
    assert os.path.isfile(tmp_path / "copy.bndb") and ui.UIContext.opened == []
    bn.queue_answers("get_choice_input", 0)
    bn.queue_answers("get_save_filename_input", str(tmp_path / "missing-folder" / "copy.bndb"))
    run(bn, "Restore a Backup...", db_view)
    assert bn.message_boxes[-1]["text"].startswith("Autosave could not restore the backup of sample.exe.bndb: ")
    assert bn.message_boxes[-1]["icon"] == bn.MessageBoxIcon.ErrorIcon
    ui.UIContext.active = False
    bn.queue_answers("get_choice_input", 0)
    bn.queue_answers("get_save_filename_input", str(tmp_path / "again.bndb"))
    bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton)
    run(bn, "Restore a Backup...", db_view)
    assert bn.message_boxes[-1]["text"].startswith("Open the restored copy with File > Open:")
    monkeypatch.setattr(plugin.adapter, "show_message", lambda level, text: (_ for _ in ()).throw(RuntimeError("x")))
    plugin._after_restore("x", plugin.BackupInfo("/b/x", 1, 0.0), "/t", "boom")
    assert bn.logs("error", "Autosave Restore a Backup failed")


def test_restored_copies_of_project_files_go_next_to_the_project(bn, ui, load_plugin, clock, wall, tmp_path):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    project_dir = tmp_path / "Case.bnpr"
    view = bn.open_project_database(str(project_dir))
    file, frame = ui.simulate_open(view)
    run(bn, "Save and Back Up Now", view)
    service.run_once()
    folder = os.path.join(str(project_dir) + PROJECT_BACKUP_SUFFIX, view.file.project_file.id)
    assert len(os.listdir(folder)) == 2
    assert sorted(os.listdir(project_dir / "data" / "4c")) == ["4c9a01e2b7d34f0e"]
    bn.queue_answers("get_choice_input", 0)
    run(bn, "Restore a Backup...", view)
    suggested = bn.interaction_calls[-1][1][2]
    assert os.path.dirname(suggested) == str(tmp_path)
    assert os.path.basename(suggested).startswith("malware.exe.restored-") and suggested.endswith(".bndb")


REFUSED = "never replaces the open database"


def _restore_to(bn, view, target):
    """Run Restore a Backup..., choosing the newest backup and ``target`` as the new file."""
    bn.queue_answers("get_choice_input", 0)
    bn.queue_answers("get_save_filename_input", str(target))
    run(bn, "Restore a Backup...", view)


def _restore_tasks(bn):
    return [task for task in bn.BackgroundTaskThread.started if task.progress_history[0].startswith("Autosave: restoring")]


def _backed_up(bn, plugin, clock, wall, view):
    service = controlled(plugin, clock, wall)
    run(bn, "Save and Back Up Now", view)
    service.run_once()
    return service


def test_restoring_onto_a_hard_link_of_the_open_database_is_refused(bn, ui, load_plugin, clock, wall, db_view, tmp_path):
    plugin = load_plugin()
    _backed_up(bn, plugin, clock, wall, db_view)
    alias = tmp_path / "alias.bndb"
    try:
        os.link(db_view.file.filename, str(alias))
    except (AttributeError, NotImplementedError, OSError):
        pytest.skip("hard links are not available here")
    before = alias.read_bytes()
    _restore_to(bn, db_view, alias)
    assert REFUSED in bn.message_boxes[-1]["text"]
    assert alias.read_bytes() == before and _restore_tasks(bn) == []


def test_restoring_onto_another_spelling_of_the_open_database_is_refused(
    bn, ui, load_plugin, clock, wall, db_view, tmp_path, monkeypatch
):
    """On a case-insensitive file system (macOS) other letter case names the same file."""
    plugin = load_plugin()
    _backed_up(bn, plugin, clock, wall, db_view)
    database = db_view.file.filename
    cased = os.path.join(os.path.dirname(database), "SAMPLE.EXE.BNDB")
    real_lexists, real_samefile = os.path.lexists, os.path.samefile
    monkeypatch.setattr(os.path, "lexists", lambda path: path == cased or real_lexists(path))
    monkeypatch.setattr(os.path, "samefile", lambda a, b: {a, b} == {cased, database} or real_samefile(a, b))
    before = pathlib.Path(database).read_bytes()
    _restore_to(bn, db_view, cased)
    assert REFUSED in bn.message_boxes[-1]["text"]
    assert pathlib.Path(database).read_bytes() == before and _restore_tasks(bn) == []


def test_restoring_onto_another_open_database_is_refused(bn, ui, load_plugin, clock, wall, db_view, tmp_path):
    plugin = load_plugin()
    service = _backed_up(bn, plugin, clock, wall, db_view)
    other = bn.open_database(str(tmp_path / "other.bndb"))
    ui.simulate_open(other)
    service.run_once()  # Autosave now handles the other database too
    before = pathlib.Path(other.file.filename).read_bytes()
    _restore_to(bn, db_view, other.file.filename)
    assert REFUSED in bn.message_boxes[-1]["text"]
    assert pathlib.Path(other.file.filename).read_bytes() == before and _restore_tasks(bn) == []


def test_restoring_into_the_backup_folder_is_refused(bn, ui, load_plugin, clock, wall, db_view):
    """A copy there would be taken for a backup and pruned."""
    plugin = load_plugin()
    _backed_up(bn, plugin, clock, wall, db_view)
    folder = default_backup_dir(db_view.file.filename)
    names = backups_of(db_view.file.filename)
    _restore_to(bn, db_view, os.path.join(folder, "copy.bndb"))
    assert REFUSED in bn.message_boxes[-1]["text"]
    assert backups_of(db_view.file.filename) == names and _restore_tasks(bn) == []


def test_restoring_shows_progress_and_can_be_cancelled(bn, ui, load_plugin, clock, wall, db_view, tmp_path):
    plugin = load_plugin()
    _backed_up(bn, plugin, clock, wall, db_view)
    target = tmp_path / "restored.bndb"
    bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.NoButton)
    _restore_to(bn, db_view, target)
    (task,) = _restore_tasks(bn)
    assert task.can_cancel and task.finished
    assert task.progress_history[0] == "Autosave: restoring a backup of sample.exe.bndb"
    assert "Autosave: restoring a backup of sample.exe.bndb (100%)" in task.progress_history
    assert target.is_file()
    # Cancel: nothing is written, no temporary file is left, and it is not reported as an error.
    # (Only the restore is cancelled: listing the backups is a cancellable task too.)
    bn.BackgroundTaskThread.cancel_on_start = "Autosave: restoring"
    cancelled = tmp_path / "cancelled.bndb"
    _restore_to(bn, db_view, cancelled)
    assert len(_restore_tasks(bn)) == 2 and _restore_tasks(bn)[-1].cancelled
    assert not cancelled.exists()
    assert [name for name in os.listdir(tmp_path) if name.startswith(".autosave-")] == []
    box = bn.message_boxes[-1]
    assert box["text"] == "The restore of sample.exe.bndb was cancelled; nothing was written."
    assert box["icon"] == bn.MessageBoxIcon.InformationIcon


def test_restore_names_survive_odd_timestamps(load_plugin):
    plugin = load_plugin()
    location = plugin.BackupLocation(database_path="/w/a.bndb", directory="/w/a.bndb.backups", name="a.bndb")
    name = plugin._restore_name(location, plugin.BackupInfo("/b/x", 1, 1e18), False)
    assert name.endswith("a.restored-backup.bndb")
    assert plugin._same_file("a\x00b", "a\x00b") is True


def test_the_baseline_is_marked_in_the_restore_list(bn, ui, load_plugin, clock, wall, db_view):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    ui.simulate_open(db_view)
    run(bn, "Save and Back Up Now", db_view)
    service.run_once()
    wall.advance(30)
    run(bn, "Restore a Backup...", db_view)  # cancelled at the choice
    newest, baseline = bn.interaction_calls[-1][1][2]
    assert baseline.endswith(", as opened (before the first autosave)")
    assert " - " not in newest and " - " not in baseline  # now distinguishable without file names


def test_restoring_asks_before_replacing_the_file_the_added_extension_names(bn, ui, load_plugin, clock, wall, db_view, tmp_path):
    """The save dialog only confirmed the name as typed ('analysis'); the copy goes
    to 'analysis.bndb', which may be another database: it is never silently replaced."""
    plugin = load_plugin()
    _backed_up(bn, plugin, clock, wall, db_view)
    other = tmp_path / "analysis.bndb"
    other.write_bytes(b"another database")
    bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.NoButton)
    _restore_to(bn, db_view, tmp_path / "analysis")
    assert other.read_bytes() == b"another database" and not _restore_tasks(bn)
    assert bn.message_boxes[-1]["text"] == f"{other} already exists. Replace it with the restored copy?"
    assert bn.logs("info", f"{other} already exists and was kept")
    bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton, bn.MessageBoxButtonResult.NoButton)
    _restore_to(bn, db_view, tmp_path / "analysis")
    assert other.read_bytes() != b"another database" and len(_restore_tasks(bn)) == 1
    # A name that is refused anyway (the open database) is refused without asking first.
    boxes = len(bn.message_boxes)
    _restore_to(bn, db_view, tmp_path / "sample.exe")
    assert len(bn.message_boxes) == boxes + 1 and REFUSED in bn.message_boxes[-1]["text"]
    assert len(_restore_tasks(bn)) == 1


def test_restoring_headless_keeps_the_file_the_added_extension_names(bn, load_plugin, clock, wall, db_view, tmp_path):
    """Headless, nobody can confirm replacing it: the file is kept and the log says why."""
    plugin = load_plugin()
    _backed_up(bn, plugin, clock, wall, db_view)
    other = tmp_path / "analysis.bndb"
    other.write_bytes(b"another database")
    bn.set_ui_enabled(False)
    _restore_to(bn, db_view, tmp_path / "analysis")
    assert other.read_bytes() == b"another database" and not _restore_tasks(bn)
    assert bn.logs("info", f"Autosave did not restore the backup of sample.exe.bndb: {other} already exists")


def test_listing_the_backups_can_be_cancelled(bn, ui, load_plugin, clock, wall, db_view):
    """The folder listing runs in a task with a Cancel button; once cancelled, its
    result is thrown away and nothing more is shown."""
    plugin = load_plugin()
    _backed_up(bn, plugin, clock, wall, db_view)
    bn.BackgroundTaskThread.cancel_on_start = True
    boxes, reports = len(bn.message_boxes), len(bn.reports)
    for command in ("Restore a Backup...", "Show Status", "Open Backup Folder"):
        run(bn, command, db_view)
    listings = bn.BackgroundTaskThread.started[-3:]
    assert all(task.can_cancel and task.cancelled and task.finished for task in listings)
    assert len(bn.message_boxes) == boxes and len(bn.reports) == reports
    assert not [call for call in bn.interaction_calls if call[0] == "get_choice_input"]
    for title in ("Restore a Backup", "Show Status", "Open Backup Folder"):
        assert bn.logs("info", f"Autosave {title} was cancelled.")
    assert not bn.logs("error", "failed")


def test_backup_choices_can_be_shown_for_any_database_name(load_plugin):
    """Binary Ninja encodes each choice as Latin-1; backups told apart by their file
    name must still be offered when the database name is outside Latin-1."""
    plugin = load_plugin()
    folder = os.path.join("x", "\u89e3\u6790.bndb.backups")
    backups = [
        plugin.BackupInfo(os.path.join(folder, "\u89e3\u6790.20270115T080000.001Z.bndb"), 8192, 1_800_000_000.4),
        plugin.BackupInfo(os.path.join(folder, "\u89e3\u6790.20270115T080000.000Z.bndb"), 8192, 1_800_000_000.2),
    ]
    choices = plugin._backup_choices(backups, 1_800_000_060.0, None)
    for choice in choices:
        choice.encode("charmap")  # what get_choice_input does
    assert len(set(choices)) == 2 and choices[0].endswith(" - ??.20270115T080000.001Z.bndb")


def test_backup_choices_for_thousands_of_backups_are_quick(load_plugin):
    """The list is built on the UI thread: it must not take quadratic time."""
    import time

    plugin = load_plugin()
    backups = [plugin.BackupInfo(f"/b/x.{index}.bndb", 1, 1_800_000_000.0 - index) for index in range(40_000)]
    started = time.perf_counter()
    choices = plugin._backup_choices(backups, 1_800_000_000.0, None)
    elapsed = time.perf_counter() - started
    assert len(choices) == 40_000 and len(set(choices)) == 40_000
    if os.environ.get("AUTOSAVE_PERF"):  # clock budgets are opt-in: shared CI runners are slower
        assert elapsed < 5.0


def test_backup_folders_are_read_off_the_ui_thread(bn, ui, load_plugin, clock, wall, db_view, tmp_path, monkeypatch):
    """A backup folder on a network share that stopped answering can block for a
    long time: Show Status, Restore a Backup and Open Backup Folder read the
    folders in a background task, never on the user interface's thread."""
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    run(bn, "Enable for This File", db_view)
    run(bn, "Save and Back Up Now", db_view)
    service.run_once()
    assert service.statuses()
    reads = []
    real_scandir, real_isdir = os.scandir, os.path.isdir

    def in_task():
        started = bn.BackgroundTaskThread.started
        return bool(started) and not started[-1].finished

    def scandir(*args, **kwargs):
        reads.append(in_task())
        return real_scandir(*args, **kwargs)

    def isdir(path):
        reads.append(in_task())
        return real_isdir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    monkeypatch.setattr(os.path, "isdir", isdir)
    for command in ("Show Status", "Restore a Backup...", "Open Backup Folder"):
        reads.clear()
        run(bn, command, db_view)
        assert reads and all(reads), command
    assert bn.reports[-1]["title"] == "Autosave Status"
    monkeypatch.setattr(plugin, "list_backups", lambda *args: (_ for _ in ()).throw(OSError("unreachable")))
    run(bn, "Restore a Backup...", db_view)
    assert bn.logs("error", "Autosave Restore a Backup failed")
    monkeypatch.setattr(plugin, "list_backups", lambda *args: [])
    monkeypatch.setattr(plugin, "_offer_backups", lambda *args: (_ for _ in ()).throw(RuntimeError("x")))
    count = len(bn.logs("error", "Autosave Restore a Backup failed"))
    run(bn, "Restore a Backup...", db_view)
    assert len(bn.logs("error", "Autosave Restore a Backup failed")) == count + 1
