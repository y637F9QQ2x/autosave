"""Compare the fake API and Autosave's call sites with the real Binary Ninja API.

The real ``binaryninja`` package is never imported (it needs the licensed native
core); its Python sources are parsed with ``ast``, and the names Autosave uses from
the compiled ``binaryninjaui`` module are looked up in the binary.  The module is
skipped when no installation is found.  Set ``BN_API_PATH`` to the directory that
contains the ``binaryninja`` package to check a specific installation.
"""

from __future__ import annotations

import ast
import glob
import inspect
import os
from typing import Any

import binaryninja as fake
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _candidates():
    configured = os.environ.get("BN_API_PATH")
    if configured:
        yield configured
    local = os.environ.get("LOCALAPPDATA")
    if local:
        yield os.path.join(local, "Programs", "Vector35", "BinaryNinja", "python")
    yield os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Vector35", "BinaryNinja", "python")
    yield "/Applications/Binary Ninja.app/Contents/Resources/python"
    yield os.path.expanduser("~/binaryninja/python")
    yield "/opt/binaryninja/python"


def _find_api() -> str | None:
    for base in _candidates():
        if os.path.isfile(os.path.join(base, "binaryninja", "binaryview.py")):
            return base
    return None


BASE = _find_api()
API = None if BASE is None else os.path.join(BASE, "binaryninja")
pytestmark = pytest.mark.skipif(API is None, reason="Binary Ninja's Python API sources were not found")

_TREES: dict[str, ast.Module] = {}


def _module(name: str) -> ast.Module:
    if name not in _TREES:
        assert API is not None
        with open(os.path.join(API, name + ".py"), encoding="utf-8") as handle:
            _TREES[name] = ast.parse(handle.read())
    return _TREES[name]


def _definition(module: str, qualname: str) -> ast.AST:
    scope: list[ast.stmt] = _module(module).body
    node: ast.AST | None = None
    for part in qualname.split("."):
        matches = [n for n in scope if isinstance(n, (ast.ClassDef, ast.FunctionDef)) and n.name == part]
        assert matches, f"{module}.{qualname} does not exist in the real API"
        node = matches[0]
        scope = node.body  # type: ignore[attr-defined]
    assert node is not None
    return node


def _real_parameters(module: str, qualname: str) -> list[str]:
    func = _definition(module, qualname)
    assert isinstance(func, ast.FunctionDef)
    args = func.args
    names = [arg.arg for arg in args.posonlyargs + args.args]
    if names and names[0] in ("self", "cls"):
        names = names[1:]
    return names + [arg.arg for arg in args.kwonlyargs]


def _decorated_as(node: ast.AST, name: str) -> bool:
    return isinstance(node, ast.FunctionDef) and any(
        isinstance(decorator, ast.Name) and decorator.id == name for decorator in node.decorator_list
    )


# (real module, qualified name, fake object): every API function Autosave calls.
FUNCTIONS: list[tuple[str, str, Any]] = [
    ("plugin", "PluginCommand.register", fake.PluginCommand.register),
    ("plugin", "BackgroundTaskThread.__init__", fake.BackgroundTaskThread.__init__),
    ("plugin", "BackgroundTaskThread.start", fake.BackgroundTaskThread.start),
    ("plugin", "BackgroundTaskThread.join", fake.BackgroundTaskThread.join),
    ("plugin", "BackgroundTaskThread.run", fake.BackgroundTaskThread.run),
    ("settings", "Settings.__init__", fake.Settings.__init__),
    ("settings", "Settings.register_group", fake.Settings.register_group),
    ("settings", "Settings.register_setting", fake.Settings.register_setting),
    ("settings", "Settings.contains", fake.Settings.contains),
    ("settings", "Settings.get_bool", fake.Settings.get_bool),
    ("settings", "Settings.get_integer", fake.Settings.get_integer),
    ("settings", "Settings.get_string", fake.Settings.get_string),
    ("settings", "Settings.set_bool", fake.Settings.set_bool),
    ("settings", "Settings.set_integer", fake.Settings.set_integer),
    ("settings", "Settings.set_string", fake.Settings.set_string),
    ("interaction", "show_markdown_report", fake.show_markdown_report),
    ("interaction", "show_message_box", fake.show_message_box),
    ("interaction", "get_directory_name_input", fake.get_directory_name_input),
    ("interaction", "get_choice_input", fake.get_choice_input),
    ("interaction", "get_large_choice_input", fake.get_large_choice_input),
    ("interaction", "get_save_filename_input", fake.get_save_filename_input),
    ("filemetadata", "SaveSettings.__init__", fake.SaveSettings.__init__),
    ("filemetadata", "SaveSettings.set_option", fake.SaveSettings.set_option),
    ("filemetadata", "SaveSettings.is_option_set", fake.SaveSettings.is_option_set),
    ("mainthread", "execute_on_main_thread", fake.execute_on_main_thread),
    ("mainthread", "execute_on_main_thread_and_wait", fake.execute_on_main_thread_and_wait),
    ("mainthread", "is_main_thread", fake.is_main_thread),
    ("log", "log_debug", fake.log_debug),
    ("log", "log_info", fake.log_info),
    ("log", "log_warn", fake.log_warn),
    ("log", "log_error", fake.log_error),
    ("binaryview", "BinaryView.save_auto_snapshot", fake.FakeBinaryView.save_auto_snapshot),
    ("binaryview", "BinaryView.create_database", fake.FakeBinaryView.create_database),
    ("binaryview", "BinaryView.get_view_of_type", fake.FakeBinaryView.get_view_of_type),
    ("binaryview", "BinaryView.read", fake.FakeBinaryView.read),
    ("binaryview", "BinaryView.write", fake.FakeBinaryView.write),
    ("binaryview", "BinaryView.set_comment_at", fake.FakeBinaryView.set_comment_at),
    ("binaryview", "BinaryView.store_metadata", fake.FakeBinaryView.store_metadata),
    ("binaryview", "BinaryView.query_metadata", fake.FakeBinaryView.query_metadata),
    ("binaryview", "BinaryView.remove_metadata", fake.FakeBinaryView.remove_metadata),
    ("binaryview", "BinaryView.define_user_symbol", fake.FakeBinaryView.define_user_symbol),
    ("filemetadata", "FileMetadata.save_auto_snapshot", fake.FakeFileMetadata.save_auto_snapshot),
    ("filemetadata", "FileMetadata.create_database", fake.FakeFileMetadata.create_database),
    ("filemetadata", "FileMetadata.get_view_of_type", fake.FakeFileMetadata.get_view_of_type),
    ("filemetadata", "FileMetadata.close", fake.FakeFileMetadata.close),
    ("types", "Symbol.__init__", fake.Symbol.__init__),
]

PROPERTIES = [
    ("binaryview", "BinaryView", ["file", "view_type", "analysis_progress", "modified", "has_database"]),
    (
        "filemetadata",
        "FileMetadata",
        ["session_id", "filename", "original_filename", "modified", "has_database", "raw", "existing_views",
         "project_file", "display_name", "is_container_entry"],
    ),
    ("plugin", "BackgroundTask", ["progress", "cancelled", "can_cancel", "finished"]),
    ("project", "ProjectFile", ["project", "id", "name"]),
    ("project", "Project", ["id", "path", "name"]),
]

ENUMS = {
    "AnalysisState": fake.AnalysisState,
    "SymbolType": fake.SymbolType,
    "SymbolBinding": fake.SymbolBinding,
    "HighlightStandardColor": fake.HighlightStandardColor,
    "MessageBoxButtonSet": fake.MessageBoxButtonSet,
    "MessageBoxIcon": fake.MessageBoxIcon,
    "MessageBoxButtonResult": fake.MessageBoxButtonResult,
    "SettingsScope": fake.SettingsScope,
    "LogLevel": fake.LogLevel,
    "SegmentFlag": fake.SegmentFlag,
    "SectionSemantics": fake.SectionSemantics,
    "SaveOption": fake.SaveOption,
}


@pytest.mark.parametrize("module, qualname, fake_object", FUNCTIONS, ids=[f"{m}.{q}" for m, q, _ in FUNCTIONS])
def test_fake_signatures_match_the_real_api(module, qualname, fake_object):
    real = _real_parameters(module, qualname)
    parameters = list(inspect.signature(fake_object).parameters.values())
    if parameters and parameters[0].name in ("self", "cls"):
        parameters = parameters[1:]
    names = [p.name for p in parameters if p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)]
    assert names == real[: len(names)], f"fake {qualname}{names} differs from real {real}"
    assert len(names) >= len([n for n in real if n != "handle"]), f"fake {qualname} lacks parameters of {real}"


@pytest.mark.parametrize("module, cls, names", PROPERTIES, ids=[f"{m}.{c}" for m, c, _ in PROPERTIES])
def test_used_properties_exist_in_the_real_api(module, cls, names):
    body = _definition(module, cls).body  # type: ignore[attr-defined]
    properties = {node.name for node in body if _decorated_as(node, "property")}
    missing = sorted(set(names) - properties)
    assert not missing, f"{cls} lacks properties {missing}"


def test_analysis_progress_fields():
    node = _definition("binaryview", "AnalysisProgress")
    fields = [statement.target.id for statement in node.body if isinstance(statement, ast.AnnAssign)]  # type: ignore[attr-defined]
    assert fields == ["state", "count", "total"]
    assert [field for field in fake.AnalysisProgress.__dataclass_fields__] == fields


@pytest.mark.parametrize("name", sorted(ENUMS))
def test_enum_values_match_the_real_api(name):
    node = _definition("enums", name)
    real = {
        target.id: statement.value.value
        for statement in node.body  # type: ignore[attr-defined]
        if isinstance(statement, ast.Assign) and isinstance(statement.value, ast.Constant)
        for target in statement.targets
        if isinstance(target, ast.Name)
    }
    assert {key: member.value for key, member in ENUMS[name].__members__.items()} == real


def test_busy_states_are_real_analysis_states():
    from autosave.bn_adapter import BUSY_STATES

    node = _definition("enums", "AnalysisState")
    real = {
        target.id: statement.value.value
        for statement in node.body  # type: ignore[attr-defined]
        if isinstance(statement, ast.Assign)
        for target in statement.targets
        if isinstance(target, ast.Name)
    }
    assert BUSY_STATES <= set(real)
    # The numeric fallback relies on every busy state, and only those, being >= 3.
    assert {name for name, value in real.items() if value >= 3} == set(BUSY_STATES)


def test_top_level_names_used_by_autosave_are_exported():
    tree = _module("__init__")
    star_imports = {node.module for node in tree.body if isinstance(node, ast.ImportFrom) and node.names[0].name == "*"}
    assert {"plugin", "settings", "interaction", "enums", "mainthread", "binaryview", "filemetadata"} <= star_imports
    log_names = {
        alias.name
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.module == "log"
        for alias in node.names
    }
    assert {"log_debug", "log_info", "log_warn", "log_error"} <= log_names
    defined = {node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef))}
    assert {"core_ui_enabled", "UIPluginInHeadlessError"} <= defined
    for module in ("plugin", "settings", "interaction", "enums", "mainthread", "binaryview", "filemetadata"):
        assert not any(
            isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets)
            for node in _module(module).body
        ), f"{module} defines __all__, star exports may hide names"


def test_settings_are_copied_into_the_resource_scope_unless_they_ignore_it():
    """Why the stand-in copies settings into a view's resource scope when it is opened
    (binaryninja.snapshot_resource_settings) and why every Autosave setting ignores
    the project and resource scopes: the real API documents both."""
    doc = " ".join((ast.get_docstring(_definition("settings", "Settings")) or "").split())
    assert (
        "settings from the *'default'* schema that impact analysis are serialized from Default, User, and Project "
        "scope into Resource scope during initial BinaryView analysis" in doc
    )
    assert "regardless if Default, User, or Project settings have been modified" in doc
    assert (
        'should use the *"ignore"* property to exclude *"SettingsProjectScope"* and *"SettingsResourceScope"*' in doc
    )
    assert '"ignore"' in doc and "SettingsResourceScope" in doc


def test_saving_marshals_to_the_main_thread_and_takes_no_lock():
    """Why the adapter may call the save APIs from the main thread itself."""
    for module, qualname in (("binaryview", "BinaryView.create_database"),):
        doc = ast.get_docstring(_definition(module, qualname)) or ""
        assert "run on the main thread" in doc


def _plugin_call_sites() -> list[tuple[str, ast.Call]]:
    calls = []
    for name in ("plugin.py", "bn_adapter.py"):
        with open(os.path.join(ROOT, "autosave", name), encoding="utf-8") as handle:
            tree = ast.parse(handle.read())
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            target = node.func
            if isinstance(target.value, ast.Name) and target.value.id == "bn":
                calls.append((target.attr, node))
            elif (
                isinstance(target.value, ast.Attribute)
                and isinstance(target.value.value, ast.Name)
                and target.value.value.id == "bn"
            ):
                calls.append((f"{target.value.attr}.{target.attr}", node))
    return calls


_LOCATIONS = {
    "core_ui_enabled": "__init__",
    "is_main_thread": "mainthread",
    "execute_on_main_thread_and_wait": "mainthread",
    "show_markdown_report": "interaction",
    "PluginCommand.register": "plugin",
    "BackgroundTaskThread.__init__": "plugin",
    "execute_on_main_thread": "mainthread",
    "show_message_box": "interaction",
    "get_choice_input": "interaction",
    "get_large_choice_input": "interaction",
    "get_save_filename_input": "interaction",
    "user_directory": "__init__",
    "Settings": None,
}


def test_call_sites_fit_the_real_signatures():
    seen = set()
    for name, call in _plugin_call_sites():
        assert name in _LOCATIONS, f"bn.{name} is used but not checked against the real API"
        seen.add(name)
        module = _LOCATIONS[name]
        if module is None:
            continue
        real = _real_parameters(module, name)
        positional = len(call.args) - (1 if name.endswith("__init__") else 0)  # explicit self
        assert positional <= len(real), f"bn.{name} gets {positional} positional arguments"
        for keyword in call.keywords:
            assert keyword.arg in real, f"bn.{name} has no parameter {keyword.arg!r}"
    assert {"PluginCommand.register", "execute_on_main_thread_and_wait", "show_markdown_report"} <= seen


def _ui_binary() -> str | None:
    if BASE is None:
        return None
    found = sorted(glob.glob(os.path.join(BASE, "binaryninjaui", "binaryninjaui*")))
    found += sorted(glob.glob(os.path.join(BASE, "binaryninjaui*.so")))
    found = [path for path in found if not path.endswith(".py")]
    return found[0] if found else None


UI_NAMES = [
    "UIContextNotification",
    "registerNotification",
    "unregisterNotification",
    "OnAfterOpenFile",
    "OnAfterSaveFile",
    "OnBeforeCloseFile",
    "OnAfterCloseFile",
    "OnViewChange",
    "OnAddressChange",
    "getMetadata",
    "getCurrentBinaryView",
    "getFileContext",
    "getCurrentViewFrame",
    "activeContext",
    "openFilename",
]


def test_ui_names_exist_in_the_real_ui_module():
    binary = _ui_binary()
    if binary is None:
        pytest.skip("the compiled binaryninjaui module was not found")
    with open(binary, "rb") as handle:
        data = handle.read()
    missing = [name for name in UI_NAMES if name.encode() not in data]
    assert not missing, f"binaryninjaui lacks {missing}"
    import binaryninjaui as fake_ui

    for name in UI_NAMES:
        if name.startswith("On"):
            assert hasattr(fake_ui.UIContextNotification, name)


def test_real_ui_module_refuses_headless_use():
    path = os.path.join(BASE or "", "binaryninjaui", "__init__.py")
    if not os.path.isfile(path):
        pytest.skip("binaryninjaui/__init__.py was not found")
    with open(path, encoding="utf-8") as handle:
        assert "UIPluginInHeadlessError" in handle.read()
