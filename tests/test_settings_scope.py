"""Every Autosave setting is the user's, and one file is opted out with its own state.

Binary Ninja copies every registered setting that does not ignore the resource
scope into a file's resource scope during the file's first analysis (the note in
the ``Settings`` docstring of ``binaryninja/settings.py``), and that copy, kept in
the database, wins over later changes to the user's settings.  The stand-in
models that copy (``binaryninja.snapshot_resource_settings``), so these tests fail
if a setting loses its "ignore" or a setting is read with the view again.
"""

from __future__ import annotations

import json
import os

import pytest

from autosave.core.layout import default_backup_dir

MENU = "Autosave\\"
README = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "README.md")
KEPT_OFF = "Disable for This File was used, and kept for later openings"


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


def backups_of(path):
    folder = default_backup_dir(str(path))
    return sorted(os.listdir(folder)) if os.path.isdir(folder) else []


@pytest.fixture
def db_view(bn, tmp_path):
    return bn.open_database(str(tmp_path / "sample.exe.bndb"))


# ------------------------------------------------------- the stand-in's model


def test_the_stand_in_copies_analysis_settings_into_the_resource_scope(bn, ui, load_plugin, db_view):
    load_plugin()
    settings = bn.Settings()
    settings.register_group("analysis", "Analysis")
    properties = {"title": "x", "type": "boolean", "default": True, "description": "x"}
    assert settings.register_setting("analysis.example", json.dumps(properties))
    ui.simulate_open(db_view)
    session = db_view.file.session_id
    copied = {key for (owner, key) in bn.Settings.resource_values if owner == session}
    assert copied == {"analysis.example"}  # and not one autosave.* setting
    settings.set_bool("analysis.example", False)
    assert settings.get_bool("analysis.example", db_view) is True  # the copy wins for that file
    assert settings.get_bool("analysis.example") is False
    assert bn.snapshot_resource_settings(object()) == []  # not a view: nothing to copy into


# --------------------------------------------- user changes reach open files


def test_turning_start_automatically_off_stops_files_opened_while_it_was_on(bn, ui, load_plugin, clock, wall,
                                                                             db_view):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    ui.simulate_open(db_view)  # the first analysis: Binary Ninja copies what it may into the file
    key = db_view.file.session_id
    assert service.is_automatic(key)
    bn.Settings().set_bool("autosave.enabled", False)
    clock.advance(10)
    service.run_once()
    assert not service.contains(key)
    assert bn.logs("info", "Autosave stopped for sample.exe.bndb: Start Automatically was turned off.")
    db_view.set_comment_at(0x10, "x")
    clock.advance(10_000)
    service.run_once()
    assert db_view.file.saves == []


def test_turning_start_automatically_on_adopts_files_opened_while_it_was_off(bn, ui, load_plugin, clock, wall,
                                                                              db_view):
    plugin = load_plugin()
    bn.Settings().set_bool("autosave.enabled", False)
    service = controlled(plugin, clock, wall)
    file, frame = ui.simulate_open(db_view)
    assert len(service) == 0
    bn.Settings().set_bool("autosave.enabled", True)
    clock.advance(10)
    service.run_once()
    ui.simulate_activity(frame)
    key = db_view.file.session_id
    assert service.is_automatic(key)
    clock.advance(10)
    service.run_once()
    assert service.is_automatic(key)  # not stopped again by a value kept for the file


def test_other_settings_changed_after_opening_reach_open_files(bn, ui, load_plugin, clock, wall, db_view):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    ui.simulate_open(db_view)
    key = db_view.file.session_id
    settings = bn.Settings()
    settings.set_integer("autosave.intervalSeconds", 60)
    settings.set_bool("autosave.trimSnapshots", True)
    settings.set_bool("autosave.baselineBackup", False)
    clock.advance(10)  # the settings are reloaded at most every 10 seconds
    db_view.set_comment_at(0x10, "x")
    service.run_once()
    assert service.status(key).seconds_until_save == 60
    clock.advance(60)
    assert service.run_once() == 1
    assert db_view.file.save_settings[-1].is_option_set(bn.SaveOption.TrimSnapshots)
    assert len(backups_of(db_view.file.filename)) == 1  # no baseline backup
    settings.set_bool("autosave.backupsEnabled", False)
    clock.advance(10)
    db_view.set_comment_at(0x20, "y")
    service.run_once()
    clock.advance(60)
    assert service.run_once() == 1
    assert len(backups_of(db_view.file.filename)) == 1  # backups are off now


# ------------------------------------------- values a database already carries


CARRIED = {
    "autosave.enabled": True,
    "autosave.intervalSeconds": 30,
    "autosave.maxDeferSeconds": 0,
    "autosave.createDatabase": True,
    "autosave.trimSnapshots": True,
    "autosave.backupsEnabled": True,
    "autosave.baselineBackup": True,
    "autosave.thoroughCheck": True,
}


@pytest.mark.parametrize("carried", [{"autosave.enabled": True}, {"autosave.trimSnapshots": True}, CARRIED],
                         ids=["enabled", "trimSnapshots", "all"])
def test_a_database_cannot_turn_autosaving_on_for_itself(bn, ui, load_plugin, clock, wall, db_view, carried):
    """A database saved by an older version (or crafted) carries values in its resource scope."""
    plugin = load_plugin()
    bn.Settings().set_bool("autosave.enabled", False)
    service = controlled(plugin, clock, wall)
    session = db_view.file.session_id
    for key, value in carried.items():
        bn.Settings.resource_values[(session, key)] = value
    file, frame = ui.simulate_open(db_view)
    assert len(service) == 0
    db_view.set_comment_at(0x10, "x")
    for _ in range(3):
        clock.advance(1000)
        service.run_once()
        ui.simulate_activity(frame)
    assert len(service) == 0 and db_view.file.saves == [] and backups_of(db_view.file.filename) == []
    run(bn, "Show Status", db_view)
    assert "Why: Start Automatically is off. Use Plugins > Autosave > Enable for This File." in (
        bn.reports[-1]["plaintext"])
    # Saved because the user asked: trimming follows the user's setting (off), not the database's.
    run(bn, "Save and Back Up Now", db_view)
    assert service.run_once() == 1
    assert db_view.file.save_settings[-1] is None


def test_values_a_reopened_database_carries_are_ignored(bn, ui, load_plugin, clock, wall, db_view):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    session = db_view.file.session_id
    bn.Settings.resource_values[(session, "autosave.intervalSeconds")] = 1200
    db_view.file.save_auto_snapshot()  # the database now carries the value
    db_view.file.close()
    again = bn.reopen_database(db_view.file.filename)
    assert bn.Settings.resource_values[(again.file.session_id, "autosave.intervalSeconds")] == 1200
    ui.simulate_open(again)
    again.set_comment_at(0x10, "x")
    service.run_once()
    assert service.status(again.file.session_id).seconds_until_save == 300


# --------------------------------------------------- the per-file opt-out


def test_disable_for_this_file_can_keep_the_file_off_across_reopening(bn, ui, load_plugin, clock, wall, db_view):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    file, frame = ui.simulate_open(db_view)
    bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton)
    run(bn, "Disable for This File", db_view)
    (box,) = bn.message_boxes
    assert box["buttons"] == bn.MessageBoxButtonSet.YesNoButtonSet and box["icon"] == bn.MessageBoxIcon.QuestionIcon
    assert "Also keep it off when sample.exe.bndb is opened again?" in box["text"]
    assert bn.logs("info", "Autosave stays off for sample.exe.bndb when it is opened again")
    assert not service.contains(db_view.file.session_id)
    assert db_view.modified  # kept in the file's metadata: it reaches the database with the next save
    ui.simulate_save(file, frame)
    ui.simulate_before_close(file, frame)
    ui.simulate_after_close(file, frame)
    again = bn.reopen_database(db_view.file.filename)
    assert again.query_metadata("autosave.state") == '{"neverAutosave": true, "version": 1}'
    second_file, second_frame = ui.simulate_open(again)
    assert len(service) == 0
    run(bn, "Show Status", again)
    assert KEPT_OFF in bn.reports[-1]["contents"]
    # Turning Start Automatically off and on again does not pick it up either.
    bn.Settings().set_bool("autosave.enabled", False)
    clock.advance(10)
    service.run_once()
    bn.Settings().set_bool("autosave.enabled", True)
    clock.advance(10)
    service.run_once()
    assert service.adopting
    ui.simulate_activity(second_frame)
    assert len(service) == 0
    # Enable for This File turns it back on, for later openings too.
    run(bn, "Enable for This File", again)
    assert service.is_automatic(again.file.session_id)
    assert bn.logs("info", "Autosave will also start for sample.exe.bndb again when it is opened.")
    with pytest.raises(KeyError):
        again.query_metadata("autosave.state")
    service.run_once()  # sees the change: removing the state marked the file changed
    clock.advance(300)
    assert service.run_once() == 1 and again.file.saves[-1]["ok"]  # the removal was autosaved
    ui.simulate_before_close(second_file, second_frame)
    ui.simulate_after_close(second_file, second_frame)
    third = bn.reopen_database(again.file.filename)
    ui.simulate_open(third)
    assert service.is_automatic(third.file.session_id)


def test_disable_for_this_file_lasts_until_closed_by_default(bn, ui, load_plugin, clock, wall, db_view):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    file, frame = ui.simulate_open(db_view)
    run(bn, "Disable for This File", db_view)  # the question is answered No
    assert len(bn.message_boxes) == 1 and "autosave.state" not in db_view.metadata and not db_view.modified
    assert not bn.logs("info", "stays off")
    ui.simulate_after_close(file, frame)
    again = bn.reopen_database(db_view.file.filename)
    ui.simulate_open(again)
    assert service.is_automatic(again.file.session_id)


def test_disable_for_this_file_headless_asks_nothing(bn, load_plugin, clock, wall, db_view):
    bn.set_ui_enabled(False)
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    run(bn, "Enable for This File", db_view)
    run(bn, "Disable for This File", db_view)
    assert bn.message_boxes == [] and "autosave.state" not in db_view.metadata
    assert bn.logs("info", "Autosave disabled for sample.exe.bndb until it is closed.")
    assert not service.contains(db_view.file.session_id)


@pytest.mark.parametrize(
    "stored",
    ["not json", "[]", "{}", '{"neverAutosave": true}', '{"neverAutosave": true, "version": 999}',
     '{"neverAutosave": "yes", "version": 1}', '{"neverAutosave": true, "version": true}', "[" * 5000,
     "x" * (1 << 20), 12345, None, b'{"neverAutosave": true, "version": 1}', {"neverAutosave": True, "version": 1}],
    ids=["text", "list", "empty", "no-version", "version-999", "wrong-type", "bool-version", "deep", "huge", "int",
         "none", "bytes", "dict"],
)
def test_corrupt_states_mean_nothing_is_stored(bn, ui, load_plugin, clock, wall, db_view, stored):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)
    db_view.metadata["autosave.state"] = stored
    ui.simulate_open(db_view)
    assert service.is_automatic(db_view.file.session_id)
    run(bn, "Show Status", db_view)
    assert KEPT_OFF not in bn.reports[-1]["contents"] and not bn.logs("error")


def test_unreadable_or_unwritable_metadata(bn, ui, load_plugin, clock, wall, db_view, monkeypatch):
    plugin = load_plugin()
    service = controlled(plugin, clock, wall)

    def broken(*args, **kwargs):
        raise RuntimeError("metadata store unavailable")

    monkeypatch.setattr(bn.FakeBinaryView, "query_metadata", broken)
    ui.simulate_open(db_view)
    assert service.is_automatic(db_view.file.session_id)  # unreadable: nothing is stored
    monkeypatch.setattr(bn.FakeBinaryView, "store_metadata", broken)
    bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton)
    run(bn, "Disable for This File", db_view)
    assert bn.logs("warn", "Autosave could not store the choice to keep sample.exe.bndb from being autosaved.")
    monkeypatch.undo()
    db_view.store_metadata("autosave.state", '{"neverAutosave": true, "version": 1}')
    monkeypatch.setattr(bn.FakeBinaryView, "remove_metadata", broken)
    run(bn, "Enable for This File", db_view)
    assert service.is_automatic(db_view.file.session_id)  # enabled for this session all the same
    assert bn.logs("warn", "Autosave could not clear the choice to keep sample.exe.bndb from being autosaved.")
    assert not bn.logs("error")


def test_asking_survives_a_broken_message_box(bn, load_plugin, monkeypatch):
    plugin = load_plugin(register=False)

    def broken(*args, **kwargs):
        raise RuntimeError("no main window")

    monkeypatch.setattr(bn, "show_message_box", broken)
    assert plugin.adapter.ask_yes_no("Keep it off?") is False


# ------------------------------------------------------------- documentation


def test_nothing_promises_per_file_or_per_project_settings(load_plugin):
    with open(README, encoding="utf-8") as handle:
        readme = " ".join(handle.read().split())
    lowered = readme.lower()
    for phrase in ("resource scope", "project scope", "for one project or one file", "per project", "per-project",
                   "per file", "per-file"):
        assert phrase not in lowered, phrase
    assert "Changes take effect within about ten seconds, also for files that are already open." in readme
    assert "Turning it off also stops autosaving the open files it started" in readme
    plugin = load_plugin(register=False)
    texts = [properties["description"] for _, properties in plugin.SETTINGS]
    texts += [description for _, description, _, _ in plugin.command_table()]
    for text in texts:
        assert "resource scope" not in text.lower() and "per file" not in text.lower(), text
