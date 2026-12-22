"""Restore a Backup...: a long list of backups is offered in a filterable list."""

from __future__ import annotations

import os
from datetime import datetime

import pytest

from autosave.core.retention import BackupInfo

MENU = "Autosave\\"


def run(bn, name, view):
    bn.PluginCommand.find(MENU + name)["action"](view)


@pytest.fixture
def db_view(bn, tmp_path):
    return bn.open_database(str(tmp_path / "sample.exe.bndb"))


def _listed(plugin, monkeypatch, count):
    """Make the plugin list ``count`` backups (newest first) without writing them."""
    made: list[BackupInfo] = []

    def newest_first(location, config):
        made[:] = [
            BackupInfo(os.path.join(location.directory, f"sample.exe.{index:04d}.bndb"), 8192, 1_800_000_000.0 - 60 * index)
            for index in range(count)
        ]
        return list(made)

    monkeypatch.setattr(plugin, "_newest_first", newest_first)
    return made


def _choice_calls(bn):
    return [call for call in bn.interaction_calls if call[0] in ("get_choice_input", "get_large_choice_input")]


def test_threshold_is_above_the_default_number_of_backups(load_plugin):
    plugin = load_plugin()
    # The defaults keep at most 41 backups: they still get the familiar combo box.
    assert plugin.LARGE_CHOICE_THRESHOLD == 50


@pytest.mark.parametrize("count", [1, 50])
def test_short_lists_use_the_combo_box(bn, load_plugin, db_view, monkeypatch, count):
    plugin = load_plugin()
    _listed(plugin, monkeypatch, count)
    run(bn, "Restore a Backup...", db_view)  # cancelled
    calls = _choice_calls(bn)
    assert len(calls) == 1 and calls[0][0] == "get_choice_input"
    assert calls[0][1][1] == "Restore a Backup" and len(calls[0][1][2]) == count


def test_long_lists_use_the_filterable_list(bn, load_plugin, db_view, monkeypatch, tmp_path):
    plugin = load_plugin()
    made = _listed(plugin, monkeypatch, 51)
    bn.queue_answers("get_large_choice_input", 37)
    run(bn, "Restore a Backup...", db_view)  # the file name is cancelled
    calls = _choice_calls(bn)
    assert len(calls) == 1 and calls[0][0] == "get_large_choice_input"
    prompt, title, choices = calls[0][1]
    assert (prompt, title) == ("Restore", "Restore a Backup") and len(choices) == 51
    save_call = [call for call in bn.interaction_calls if call[0] == "get_save_filename_input"]
    assert len(save_call) == 1
    # The default name of the restored copy comes from the chosen backup's time.
    stamp = datetime.fromtimestamp(made[37].timestamp).strftime("%Y%m%d-%H%M%S")
    assert os.path.basename(save_call[0][1][2]) == f"sample.exe.restored-{stamp}.bndb"
    assert os.path.dirname(save_call[0][1][2]) == str(tmp_path)


def test_long_lists_cancelled_or_out_of_range_do_nothing(bn, load_plugin, db_view, monkeypatch):
    plugin = load_plugin()
    _listed(plugin, monkeypatch, 120)
    run(bn, "Restore a Backup...", db_view)  # cancelled (None)
    bn.queue_answers("get_large_choice_input", 120)  # an index that does not exist
    run(bn, "Restore a Backup...", db_view)
    assert [call[0] for call in _choice_calls(bn)] == ["get_large_choice_input"] * 2
    assert not [call for call in bn.interaction_calls if call[0] == "get_save_filename_input"]


def test_long_lists_fall_back_to_the_combo_box_without_the_large_dialog(bn, load_plugin, db_view, monkeypatch):
    plugin = load_plugin()
    _listed(plugin, monkeypatch, 200)
    monkeypatch.delattr(bn, "get_large_choice_input")
    run(bn, "Restore a Backup...", db_view)
    calls = _choice_calls(bn)
    assert len(calls) == 1 and calls[0][0] == "get_choice_input" and len(calls[0][1][2]) == 200
