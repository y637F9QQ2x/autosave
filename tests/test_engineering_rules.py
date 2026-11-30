"""Static checks of the repository's engineering rules (no plugin code is executed)."""

from __future__ import annotations

import ast
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PACKAGE = os.path.join(ROOT, "autosave")


def _python_files(base: str, skip: tuple[str, ...] = ()) -> list[str]:
    found = []
    for directory, subdirectories, files in os.walk(base):
        subdirectories[:] = [name for name in subdirectories if name != "__pycache__" and name not in skip]
        found.extend(os.path.join(directory, name) for name in files if name.endswith(".py"))
    return sorted(found)


PACKAGE_FILES = [os.path.join(ROOT, "__init__.py")] + _python_files(PACKAGE)
CORE_FILES = _python_files(os.path.join(PACKAGE, "core"))
TEST_FILES = _python_files(os.path.join(ROOT, "tests"))
ADAPTER = os.path.join(PACKAGE, "bn_adapter.py")
PLUGIN = os.path.join(PACKAGE, "plugin.py")
# Third-party modules allowed outside the core, and where.
ALLOWED_THIRD_PARTY = {
    "binaryninja": {ADAPTER, PLUGIN},
    "binaryninjaui": {ADAPTER},
    "PySide6": {ADAPTER},
}


def _rel(path: str) -> str:
    return os.path.relpath(path, ROOT).replace(os.sep, "/")


def _tree(path: str) -> ast.Module:
    with open(path, encoding="utf-8") as handle:
        return ast.parse(handle.read(), filename=path)


def _imports(tree: ast.AST) -> list[tuple[int, str, list[str]]]:
    """(level, module, imported names) for every import statement."""
    result = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                result.append((0, alias.name, []))
        elif isinstance(node, ast.ImportFrom):
            result.append((node.level, node.module or "", [alias.name for alias in node.names]))
    return result


def test_file_lists_are_complete():
    names = {_rel(path) for path in PACKAGE_FILES}
    assert {
        "__init__.py",
        "autosave/__init__.py",
        "autosave/bn_adapter.py",
        "autosave/plugin.py",
        "autosave/core/__init__.py",
        "autosave/core/scheduler.py",
        "autosave/core/retention.py",
        "autosave/core/rotation.py",
    } <= names
    assert CORE_FILES and TEST_FILES


@pytest.mark.parametrize("path", CORE_FILES, ids=_rel)
def test_core_imports_only_the_standard_library(path):
    for level, module, _ in _imports(_tree(path)):
        if level:
            continue
        top = module.split(".")[0]
        assert top != "binaryninja", f"{_rel(path)} imports binaryninja"
        assert top in sys.stdlib_module_names, f"{_rel(path)} imports non-stdlib {module}"


@pytest.mark.parametrize("path", PACKAGE_FILES, ids=_rel)
def test_package_imports_are_relative(path):
    for level, module, _ in _imports(_tree(path)):
        if level:
            continue
        top = module.split(".")[0]
        assert top != "autosave", f"{_rel(path)} uses an absolute import of the package"
        if top in ALLOWED_THIRD_PARTY:
            assert path in ALLOWED_THIRD_PARTY[top], f"{_rel(path)} must not import {top}"
        else:
            assert top in sys.stdlib_module_names, f"{_rel(path)} imports {module}"


@pytest.mark.parametrize("path", CORE_FILES, ids=_rel)
def test_core_has_no_module_level_mutable_state(path):
    """Module-level names in the core are constants: no lists, dicts or sets to mutate."""
    for node in _tree(path).body:
        targets = []
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        names = [target.id for target in targets if isinstance(target, ast.Name)]
        if names == ["__all__"]:
            continue
        assert not isinstance(value, (ast.List, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp)), (
            f"{_rel(path)}:{node.lineno} defines mutable module state {names}"
        )


def test_entry_point_matches_the_required_shape():
    tree = _tree(os.path.join(ROOT, "__init__.py"))
    (handler,) = [node for node in tree.body if isinstance(node, ast.Try)]
    first = handler.body[0]
    assert isinstance(first, ast.ImportFrom) and first.level == 1
    assert first.module == "autosave.plugin" and [(a.name, a.asname) for a in first.names] == [("register", "_r")]
    assert [type(handler.handlers[0].type).__name__, handler.handlers[0].type.id] == ["Name", "ImportError"]


DANGEROUS_CALLS = {"eval", "exec", "compile", "__import__", "breakpoint", "input"}
DANGEROUS_MODULES = {
    "subprocess", "socket", "ssl", "urllib", "http", "ftplib", "smtplib", "telnetlib", "requests", "pickle",
    "marshal", "shelve", "ctypes", "multiprocessing", "webbrowser", "sqlite3",
}
DANGEROUS_OS = {"system", "popen", "spawnl", "spawnv", "execv", "execl", "startfile", "fork", "kill"}
SQLITE_MODULE = os.path.join(PACKAGE, "core", "sqlite_backup.py")
# sqlite3 is allowed in exactly one audited module: it copies and checks databases
# through SQLite's own API (see test_sqlite_use_is_confined_and_read_only).
AUDITED_EXCEPTIONS = {"sqlite3": {SQLITE_MODULE}}
SQLITE_FORBIDDEN_ATTRIBUTES = {
    "enable_load_extension", "load_extension", "create_function", "create_aggregate", "create_collation",
    "create_window_function", "set_authorizer", "executescript", "Binary",
}


@pytest.mark.parametrize("path", PACKAGE_FILES, ids=_rel)
def test_no_dynamic_code_processes_or_network(path):
    tree = _tree(path)
    for level, module, _ in _imports(tree):
        top = module.split(".")[0]
        allowed = path in AUDITED_EXCEPTIONS.get(top, ())
        assert level or allowed or top not in DANGEROUS_MODULES, f"{_rel(path)} imports {module}"
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                assert func.id not in DANGEROUS_CALLS, f"{_rel(path)}:{node.lineno} calls {func.id}"
            if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "os":
                assert func.attr not in DANGEROUS_OS, f"{_rel(path)}:{node.lineno} calls os.{func.attr}"


def test_sqlite_use_is_confined_and_read_only():
    """The audited sqlite3 module loads no extensions, registers no callbacks and runs
    only fixed SQL; the source database is opened read-only (mode=ro)."""
    for path in PACKAGE_FILES:
        if path == SQLITE_MODULE:
            continue
        for level, module, names in _imports(_tree(path)):
            assert level or module.split(".")[0] != "sqlite3", f"{_rel(path)} imports sqlite3"
    tree = _tree(SQLITE_MODULE)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert node.attr not in SQLITE_FORBIDDEN_ATTRIBUTES, f"sqlite_backup.py uses {node.attr}"
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "execute":
            (statement,) = node.args
            assert isinstance(statement, (ast.Constant, ast.Name)), f"line {node.lineno}: SQL must be fixed text"
            if isinstance(statement, ast.Constant):
                assert statement.value.startswith("PRAGMA "), f"line {node.lineno}: only PRAGMAs are run"
    source = open(SQLITE_MODULE, encoding="utf-8").read()
    assert '"mode=ro' in source and "uri=True" in source
    # source (read-only), new copy, merge_wal (a private copy only), check (read-only)
    assert source.count("sqlite3.connect(") == 4


@pytest.mark.parametrize("path", PACKAGE_FILES, ids=_rel)
def test_user_text_is_never_used_as_a_format_string(path):
    """Templates come from settings; only literal strings may be format strings."""
    for node in ast.walk(_tree(path)):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in ("format", "format_map"):
                assert isinstance(node.func.value, ast.Constant), f"{_rel(path)}:{node.lineno} formats a variable"


@pytest.mark.parametrize("path", PACKAGE_FILES + TEST_FILES, ids=_rel)
def test_sources_parse_with_python_310_grammar(path):
    with open(path, encoding="utf-8") as handle:
        ast.parse(handle.read(), filename=path, feature_version=(3, 10))


NEWER_NAMES = {
    ("typing", "Self"),
    ("typing", "override"),
    ("typing", "Never"),
    ("typing", "LiteralString"),
    ("typing", "assert_never"),
    ("typing", "reveal_type"),
    ("typing", "TypeVarTuple"),
    ("typing", "Unpack"),
    ("datetime", "UTC"),
    ("itertools", "batched"),
    ("enum", "StrEnum"),
    ("contextlib", "chdir"),
    ("hashlib", "file_digest"),
    ("asyncio", "TaskGroup"),
}


@pytest.mark.parametrize("path", PACKAGE_FILES + TEST_FILES, ids=_rel)
def test_no_apis_newer_than_python_310(path):
    tree = _tree(path)
    for level, module, names in _imports(tree):
        assert module.split(".")[0] != "tomllib", f"{_rel(path)} imports tomllib"
        for name in names:
            assert (module, name) not in NEWER_NAMES, f"{_rel(path)} imports {module}.{name}"
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            assert (node.value.id, node.attr) not in NEWER_NAMES, f"{_rel(path)}:{node.lineno} uses {node.value.id}.{node.attr}"
        if isinstance(node, ast.Name):
            assert node.id not in {"ExceptionGroup", "BaseExceptionGroup"}, f"{_rel(path)}:{node.lineno}"
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            assert not getattr(node, "type_params", None), f"{_rel(path)}:{node.lineno} uses PEP 695 generics"
        assert type(node).__name__ not in {"TypeAlias", "TryStar", "Match"}, f"{_rel(path)}:{node.lineno}"


@pytest.mark.parametrize("path", PACKAGE_FILES + TEST_FILES, ids=_rel)
def test_modules_with_code_use_postponed_annotations(path):
    tree = _tree(path)
    has_code = any(isinstance(node, (ast.FunctionDef, ast.ClassDef)) for node in tree.body)
    if not has_code:
        return
    future = [
        node
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.module == "__future__"
        and any(alias.name == "annotations" for alias in node.names)
    ]
    assert future, f"{_rel(path)} lacks 'from __future__ import annotations'"


def test_the_fake_api_is_the_one_under_test():
    import binaryninja
    import binaryninjaui

    assert getattr(binaryninja, "FAKE", False) and getattr(binaryninjaui, "FAKE", False)
    fake_dir = os.path.join(ROOT, "tests", "fake_binaryninja")
    assert os.path.abspath(binaryninja.__file__).startswith(fake_dir)
    assert os.path.abspath(binaryninjaui.__file__).startswith(fake_dir)
