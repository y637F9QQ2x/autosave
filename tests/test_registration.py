"""The entry point must work under whatever folder name Binary Ninja uses."""

from __future__ import annotations

import importlib.util
import os
import sys
import uuid

import binaryninja as bn
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMMANDS = [
    "Autosave\\Enable for This File",
    "Autosave\\Disable for This File",
    "Autosave\\Save and Back Up Now",
    "Autosave\\Show Status",
    "Autosave\\Pause All Files",
    "Autosave\\Resume All Files",
    "Autosave\\Open Backup Folder",
    "Autosave\\Restore a Backup...",
]


def _load_root(name: str):
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(ROOT, "__init__.py"), submodule_search_locations=[ROOT]
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def package_name():
    name = "installed_" + uuid.uuid4().hex[:12]
    yield name
    plugin = sys.modules.get(f"{name}.autosave.plugin")
    service = getattr(plugin, "_SERVICE", None)
    if service is not None:
        service.stop(timeout=2.0)
        service.clear()
    for key in [key for key in sys.modules if key == name or key.startswith(name + ".")]:
        del sys.modules[key]


def _plugin(package_name: str):
    return sys.modules[f"{package_name}.autosave.plugin"]


def test_registers_under_a_random_package_name(package_name):
    _load_root(package_name)
    assert bn.PluginCommand.names() == COMMANDS
    assert len(set(bn.PluginCommand.names())) == len(COMMANDS)
    plugin = _plugin(package_name)
    assert plugin._REGISTERED is True
    assert bn.Settings.groups == {"autosave": "Autosave"}
    assert set(bn.Settings.schema) == {key for key, _ in plugin.SETTINGS}
    assert plugin._UI_HOOKS is not None  # the fake UI is "running"
    assert not plugin.service().running  # the worker starts with the first autosaved file
    assert not bn.logs("warn") and not bn.logs("error")
    # The modules really live under the random name: nothing was hardcoded.
    for module in ("autosave", "autosave.plugin", "autosave.bn_adapter", "autosave.core.scheduler",
                   "autosave.storage.rotation", "autosave.core.retention"):
        assert f"{package_name}.{module}" in sys.modules


def test_second_register_call_is_a_no_op(package_name):
    _load_root(package_name)
    plugin = _plugin(package_name)
    registered = list(bn.PluginCommand.registered)
    schema = dict(bn.Settings.schema)
    service = plugin._SERVICE
    hooks = plugin._UI_HOOKS
    assert plugin.register() is False
    assert plugin.register() is False
    assert bn.PluginCommand.registered == registered
    assert bn.Settings.schema == schema
    assert plugin._SERVICE is service and plugin._UI_HOOKS is hooks
    import binaryninjaui

    assert binaryninjaui.notifications() == [hooks]


def test_missing_binaryninja_is_tolerated(package_name, monkeypatch):
    monkeypatch.setitem(sys.modules, "binaryninja", None)
    _load_root(package_name)  # the ImportError is swallowed by the entry point
    assert bn.PluginCommand.registered == []


def test_other_import_errors_reach_binary_ninja(package_name, monkeypatch):
    """Only a missing binaryninja is tolerated: a broken plugin module must not vanish silently."""
    broken = f"{package_name}.autosave.bn_adapter"
    monkeypatch.setitem(sys.modules, broken, None)
    with pytest.raises(ImportError) as caught:
        _load_root(package_name)
    assert caught.value.name == broken
    assert bn.PluginCommand.registered == []


class _FailingImport:
    """A meta path finder whose module raises ``error`` while it is imported."""

    def __init__(self, fullname: str, error: ImportError) -> None:
        self.fullname = fullname
        self.error = error

    def find_spec(self, fullname, path=None, target=None):
        if fullname != self.fullname:
            return None
        return importlib.util.spec_from_loader(fullname, self)

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        raise self.error


@pytest.mark.parametrize(
    "error",
    [ImportError("cannot import a helper"), ImportError("no Qt bindings", name="binaryninjaui")],
    ids=["without-a-name", "binaryninjaui"],
)
def test_import_errors_other_than_a_missing_binaryninja_surface(package_name, monkeypatch, error):
    """Inside a package only a missing binaryninja is tolerated: an ImportError without a
    module name, or one for binaryninjaui, is a bug in the plugin and must not vanish."""
    finder = _FailingImport(f"{package_name}.autosave.bn_adapter", error)
    monkeypatch.setattr(sys, "meta_path", [finder] + sys.meta_path)
    with pytest.raises(ImportError) as caught:
        _load_root(package_name)
    assert caught.value is error
    assert bn.PluginCommand.registered == [] and bn.Settings.schema == {}


def test_a_stand_alone_import_of_the_entry_point_is_tolerated(package_name):
    """A tool that imports the file outside any package cannot resolve the relative import."""
    spec = importlib.util.spec_from_file_location(
        package_name, os.path.join(ROOT, "__init__.py"), submodule_search_locations=None
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[package_name] = module
    spec.loader.exec_module(module)
    assert not module.__package__
    assert bn.PluginCommand.registered == []


def test_registered_callbacks_are_guarded(package_name):
    _load_root(package_name)
    for entry in bn.PluginCommand.registered:
        assert hasattr(entry["action"], "__wrapped__"), entry["name"]
        if entry["is_valid"] is not None:
            assert hasattr(entry["is_valid"], "__wrapped__")
            assert entry["is_valid"](object()) is False
        entry["action"](object())  # a broken view is reported, never raised
    assert bn.logs("error")
