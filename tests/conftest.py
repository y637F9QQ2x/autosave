"""Test configuration: the fake Binary Ninja modules must win over any real ones."""

from __future__ import annotations

import os
import sys

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(TESTS_DIR)
FAKE_DIR = os.path.join(TESTS_DIR, "fake_binaryninja")
_FAKED = ("binaryninja", "binaryninjaui", "PySide6")

# Order matters: this runs before any test module imports the plugin.
for _path in (REPO_ROOT, FAKE_DIR):
    while _path in sys.path:
        sys.path.remove(_path)
    sys.path.insert(0, _path)
for _name in [name for name in sys.modules if name.split(".")[0] in _FAKED]:
    del sys.modules[_name]

import importlib  # noqa: E402
import importlib.util  # noqa: E402
import uuid  # noqa: E402
from typing import Any, Callable  # noqa: E402

import binaryninja  # noqa: E402  (the fake, by construction)
import pytest  # noqa: E402
from PySide6 import QtWidgets  # noqa: E402  (the fake as well)

from autosave.storage.session import SaveResult, ViewStatus  # noqa: E402

assert getattr(binaryninja, "FAKE", False), "the real binaryninja module was imported"
assert os.path.abspath(QtWidgets.__file__).startswith(FAKE_DIR), "the real PySide6 was imported"


class FakeClock:
    """A clock that only moves when told to."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class FakeOps:
    """A scriptable implementation of the core's ViewOps protocol.

    ``save_results`` queues outcomes (SaveResult, bool or an exception to raise);
    without one, a save succeeds when the guard allows it and writes a small file.
    """

    def __init__(self, database_path: str | None = None, *, original_path: str | None = None,
                 name: str = "sample.exe.bndb") -> None:
        self.status: dict[str, Any] = {
            "closed": False,
            "modified": False,
            "busy": False,
            "database_path": database_path,
            "original_path": original_path,
            "name": name,
            "can_create_database": True,
        }
        self.save_results: list[Any] = []
        self.saves: list[tuple[str, str | None]] = []
        self.guard_results: list[bool] = []
        self.probe_error: BaseException | None = None
        self.probe_result: Any = None
        self.on_save: Callable[[FakeOps], None] | None = None
        self.content = b""
        """Payload of the SQLite database file a successful save writes."""
        self.options: list[dict[str, Any]] = []
        """Keyword options (trim_snapshots, progress) of every save call."""

    def probe(self) -> ViewStatus:
        if self.probe_error is not None:
            raise self.probe_error
        if self.probe_result is not None:
            return self.probe_result
        return ViewStatus(**self.status)

    def _save(self, kind: str, path: str | None, guard: Callable[[], bool]) -> Any:
        allowed = guard()
        self.guard_results.append(allowed)
        self.saves.append((kind, path))
        if self.on_save is not None:
            self.on_save(self)
        if self.save_results:
            result = self.save_results.pop(0)
            if isinstance(result, BaseException):
                raise result
            return result
        if not allowed:
            return SaveResult.SKIPPED
        if path:
            with open(path, "wb") as handle:
                handle.write(binaryninja.database_file(self.content + f"snapshot {len(self.saves)}".encode()))
        self.status["modified"] = False
        if kind == "create":
            self.status["database_path"] = path
        return SaveResult.SAVED

    def save(self, guard: Callable[[], bool], **options: Any) -> Any:
        self.options.append(options)
        return self._save("save", self.status["database_path"], guard)

    def create_database(self, path: str, guard: Callable[[], bool], **options: Any) -> Any:
        self.options.append(options)
        return self._save("create", path, guard)


def _database_content(path: Any) -> list[str]:
    """The logical content of an SQLite database (its SQL dump).

    Backups are made with SQLite's online backup API, which copies every page but
    keeps its own file change counter, so a backup equals its source in content,
    not byte for byte."""
    import sqlite3

    connection = sqlite3.connect(f"file:{os.fspath(path)}?mode=ro", uri=True)
    try:
        return list(connection.iterdump())
    finally:
        connection.close()


def _reset_ui() -> None:
    ui = sys.modules.get("binaryninjaui")
    if ui is not None and hasattr(ui, "reset"):
        ui.reset()
    QtWidgets.QApplication.modal_widget = None
    from PySide6 import QtGui

    QtGui.QDesktopServices.opened.clear()
    QtGui.QDesktopServices.succeed = True


@pytest.fixture(autouse=True)
def _per_handle_locks(monkeypatch):
    """Run every test with the Windows way of reading live databases, whatever the
    platform, so results do not depend on it; the POSIX way (file locks that belong
    to the process) is tested explicitly with ``process_locks=True``."""
    from autosave.storage import live_file

    monkeypatch.setattr(live_file, "PROCESS_WIDE_LOCKS", False)


@pytest.fixture(autouse=True)
def _fresh_fake_api():
    """Every test starts with an empty fake API state."""
    binaryninja.reset()
    _reset_ui()
    yield
    binaryninja.reset()
    _reset_ui()


@pytest.fixture
def bn():
    return binaryninja


@pytest.fixture
def ui():
    import binaryninjaui

    return binaryninjaui


@pytest.fixture
def qt():
    return QtWidgets


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(1000.0)


@pytest.fixture
def wall() -> FakeClock:
    return FakeClock(1_800_000_000.0)


@pytest.fixture
def fake_ops():
    return FakeOps


@pytest.fixture
def database_content():
    """``database_content(path) -> list[str]``: the SQL dump of a database file."""
    return _database_content


@pytest.fixture
def database_file():
    """``database_file(payload) -> bytes``: a real SQLite database holding ``payload``."""
    return binaryninja.database_file


@pytest.fixture
def sqlite_file():
    """``sqlite_file(payload, counter=1) -> bytes``: an SQLite-shaped database file."""
    return binaryninja.sqlite_file


@pytest.fixture
def load_plugin():
    """Load the package under a fresh random name; return its (registered) plugin module."""
    loaded: list[str] = []

    def load(*, threaded: bool = False, register: bool = True) -> Any:
        name = "autosave_" + uuid.uuid4().hex[:12]
        package_dir = os.path.join(REPO_ROOT, "autosave")
        spec = importlib.util.spec_from_file_location(
            name, os.path.join(package_dir, "__init__.py"), submodule_search_locations=[package_dir]
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        loaded.append(name)
        plugin = importlib.import_module(f"{name}.plugin")
        importlib.import_module(f"{name}.storage.live_file").PROCESS_WIDE_LOCKS = False  # as _per_handle_locks
        if register:
            assert plugin.register(threaded=threaded) is True
        return plugin

    yield load
    for name in loaded:
        plugin = sys.modules.get(f"{name}.plugin")
        service = getattr(plugin, "_SERVICE", None)
        if service is not None:
            service.stop(timeout=2.0)
            service.clear()
        for key in [key for key in sys.modules if key == name or key.startswith(name + ".")]:
            del sys.modules[key]
