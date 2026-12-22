"""A small, inspectable stand-in for the Binary Ninja Python API (tests only).

Only what Autosave and its tests touch is modelled.  Names, signatures and enum
values follow the real API (Binary Ninja 6.x); ``tests/test_api_conformance.py``
checks them against an installed copy when one is available.  Everything records
what happened so tests can assert on it, and ``reset()`` forgets it all.
"""

from __future__ import annotations

import contextlib
import enum
import itertools
import json
import os
import sqlite3
import tempfile
import threading
from dataclasses import dataclass
from typing import Any, Callable, Iterator

FAKE = True

# ===================================================================== enums
# The names and values of the public API's enums that the plugin uses (they must match
# binaryninja/enums.py, which is MIT-licensed); test_api_conformance.py compares them
# with an installed Binary Ninja.


class AnalysisState(enum.IntEnum):
    InitialState = 0
    HoldState = 1
    IdleState = 2
    DiscoveryState = 3
    DisassembleState = 4
    AnalyzeState = 5
    ExtendedAnalyzeState = 6


class SymbolType(enum.IntEnum):
    FunctionSymbol = 0
    ImportAddressSymbol = 1
    ImportedFunctionSymbol = 2
    DataSymbol = 3
    ImportedDataSymbol = 4
    ExternalSymbol = 5
    LibraryFunctionSymbol = 6
    SymbolicFunctionSymbol = 7
    LocalLabelSymbol = 8


class SymbolBinding(enum.IntEnum):
    NoBinding = 0
    LocalBinding = 1
    GlobalBinding = 2
    WeakBinding = 3


class HighlightStandardColor(enum.IntEnum):
    NoHighlightColor = 0
    BlueHighlightColor = 1
    GreenHighlightColor = 2
    CyanHighlightColor = 3
    RedHighlightColor = 4
    MagentaHighlightColor = 5
    YellowHighlightColor = 6
    OrangeHighlightColor = 7
    WhiteHighlightColor = 8
    BlackHighlightColor = 9


class MessageBoxButtonSet(enum.IntEnum):
    OKButtonSet = 0
    YesNoButtonSet = 1
    YesNoCancelButtonSet = 2


class MessageBoxIcon(enum.IntEnum):
    InformationIcon = 0
    QuestionIcon = 1
    WarningIcon = 2
    ErrorIcon = 3


class MessageBoxButtonResult(enum.IntEnum):
    NoButton = 0
    YesButton = 1
    OKButton = 2
    CancelButton = 3


class SettingsScope(enum.IntFlag):
    SettingsInvalidScope = 0
    SettingsAutoScope = 1
    SettingsDefaultScope = 2
    SettingsUserScope = 4
    SettingsProjectScope = 8
    SettingsResourceScope = 16


class LogLevel(enum.IntEnum):
    DebugLog = 0
    InfoLog = 1
    WarningLog = 2
    ErrorLog = 3
    AlertLog = 4


class SegmentFlag(enum.IntFlag):
    SegmentExecutable = 1
    SegmentWritable = 2
    SegmentReadable = 4
    SegmentContainsData = 8
    SegmentContainsCode = 16
    SegmentDenyWrite = 32
    SegmentDenyExecute = 64


class SectionSemantics(enum.IntEnum):
    DefaultSectionSemantics = 0
    ReadOnlyCodeSectionSemantics = 1
    ReadOnlyDataSectionSemantics = 2
    ReadWriteDataSectionSemantics = 3
    ExternalSectionSemantics = 4


class SaveOption(enum.IntFlag):
    RemoveUndoData = 0
    TrimSnapshots = 1
    PurgeOriginalFilenamePath = 2


class UIPluginInHeadlessError(Exception):
    pass


class SaveSettings:
    """Mirror of ``binaryninja.filemetadata.SaveSettings``."""

    def __init__(self, handle: Any = None) -> None:
        self.options: set[SaveOption] = set()

    def is_option_set(self, option: SaveOption) -> bool:
        if isinstance(option, str):
            option = SaveOption[option]
        return option in self.options

    def set_option(self, option: SaveOption, state: bool = True) -> None:
        if isinstance(option, str):
            option = SaveOption[option]
        if state:
            self.options.add(option)
        else:
            self.options.discard(option)


# =================================================================== logging

log_messages: list[tuple[str, str, str]] = []
"""``(level, logger, text)`` for every message logged."""


def _log(level: str, text: Any, logger: str) -> None:
    log_messages.append((level, logger, str(text)))


def log_debug(text: Any, logger: str = "") -> None:
    _log("debug", text, logger)


def log_info(text: Any, logger: str = "") -> None:
    _log("info", text, logger)


def log_warn(text: Any, logger: str = "") -> None:
    _log("warn", text, logger)


def log_error(text: Any, logger: str = "") -> None:
    _log("error", text, logger)


def log_alert(text: Any, logger: str = "") -> None:
    _log("alert", text, logger)


def logs(level: str | None = None, contains: str = "") -> list[str]:
    """Test helper: logged texts filtered by level and substring."""
    return [text for lvl, _, text in log_messages if (level is None or lvl == level) and contains in text]


# ========================================================= UI and main thread

_ui_enabled = True
_thread_state = threading.local()
main_thread_actions: list[str] = []
"""One entry per execute_on_main_thread(_and_wait) call."""
run_main_thread_actions = True
"""Test hook: when False, main-thread actions are dropped instead of run."""


def core_ui_enabled() -> bool:
    return _ui_enabled


def set_ui_enabled(value: bool) -> None:
    global _ui_enabled
    _ui_enabled = bool(value)


def is_main_thread() -> bool:
    return bool(getattr(_thread_state, "main", False))


def _run_as_main(func: Callable[[], Any]) -> None:
    previous = is_main_thread()
    _thread_state.main = True
    try:
        func()
    finally:
        _thread_state.main = previous


def execute_on_main_thread(func: Callable[[], Any]) -> None:
    main_thread_actions.append("async")
    if run_main_thread_actions:
        _run_as_main(func)


def execute_on_main_thread_and_wait(func: Callable[[], Any]) -> None:
    main_thread_actions.append("wait")
    if run_main_thread_actions:
        _run_as_main(func)


def user_directory() -> str:
    return os.path.join(os.path.expanduser("~"), ".binaryninja-fake")


# ============================================================= PluginCommand


class PluginCommand:
    """Records registrations in ``PluginCommand.registered``."""

    registered: list[dict[str, Any]] = []

    @classmethod
    def _record(cls, kind: str, name: str, description: str, action: Any, is_valid: Any) -> None:
        if not isinstance(name, str) or not name:
            raise TypeError("name must be a non-empty str")
        if not isinstance(description, str):
            raise TypeError("description must be a str")
        if not callable(action):
            raise TypeError("action must be callable")
        if is_valid is not None and not callable(is_valid):
            raise TypeError("is_valid must be callable or None")
        cls.registered.append(
            {"kind": kind, "name": name, "description": description, "action": action, "is_valid": is_valid}
        )

    @classmethod
    def register(
        cls, name: str, description: str, action: Callable[..., None], is_valid: Callable[..., bool] | None = None
    ) -> None:
        cls._record("global", name, description, action, is_valid)

    @classmethod
    def register_for_address(
        cls, name: str, description: str, action: Callable[..., None], is_valid: Callable[..., bool] | None = None
    ) -> None:
        cls._record("address", name, description, action, is_valid)

    @classmethod
    def register_for_function(
        cls, name: str, description: str, action: Callable[..., None], is_valid: Callable[..., bool] | None = None
    ) -> None:
        cls._record("function", name, description, action, is_valid)

    @classmethod
    def names(cls) -> list[str]:
        return [entry["name"] for entry in cls.registered]

    @classmethod
    def find(cls, name: str) -> dict[str, Any]:
        for entry in cls.registered:
            if entry["name"] == name:
                return entry
        raise KeyError(name)

    @classmethod
    def reset(cls) -> None:
        cls.registered.clear()


# ================================================================== Settings


class Settings:
    """Dict-backed settings; every instance shares the default schema.

    Like the real API (the notes in the ``Settings`` docstring of
    ``binaryninja/settings.py``, pinned by test_api_conformance.py), the first
    analysis of a view copies every registered setting that does not ignore
    ``SettingsResourceScope`` from the user (or default) scope into that view's
    resource scope, where it overrides later changes to the user scope: see
    :func:`snapshot_resource_settings`.  A value a database already carries is kept,
    and it is returned for a key even when the key now ignores the resource scope
    (the pessimistic reading of a database saved before the key did).
    """

    groups: dict[str, str] = {}
    schema: dict[str, dict[str, Any]] = {}
    values: dict[str, Any] = {}
    resource_values: dict[tuple[Any, str], Any] = {}
    """``(file session id, key) -> value`` set with SettingsResourceScope, copied
    there when a view is first analyzed, or carried by a database."""
    _types = {"array", "boolean", "number", "string", "object"}
    _zero = {"boolean": False, "number": 0, "string": "", "array": [], "object": {}}

    def __init__(self, instance_id: str | None = None, handle: Any = None) -> None:
        self.instance_id = instance_id or "default"

    def register_group(self, group: str, title: str) -> bool:
        if not isinstance(group, str) or not group or not isinstance(title, str):
            return False
        Settings.groups[group] = title
        return True

    def register_setting(self, key: str, properties: str) -> bool:
        if not isinstance(key, str) or "." not in key or key in Settings.schema:
            return False
        if key.split(".", 1)[0] not in Settings.groups:
            return False
        try:
            parsed = json.loads(properties)
        except (TypeError, ValueError):
            return False
        if not isinstance(parsed, dict):
            return False
        if not all(isinstance(parsed.get(field), str) for field in ("title", "type", "description")):
            return False
        if parsed["type"] not in self._types:
            return False
        Settings.schema[key] = parsed
        return True

    def contains(self, key: str) -> bool:
        return key in Settings.schema

    def keys(self) -> list[str]:
        return sorted(Settings.schema)

    @staticmethod
    def _resource_id(resource: Any) -> Any:
        file = getattr(resource, "file", None)
        return getattr(file, "session_id", None)

    def _get(self, key: str, resource: Any = None) -> Any:
        if resource is not None:
            scoped = (Settings._resource_id(resource), key)
            if scoped in Settings.resource_values:
                return Settings.resource_values[scoped]
        if key in Settings.values:
            return Settings.values[key]
        if key in Settings.schema:
            entry = Settings.schema[key]
            return entry.get("default", self._zero.get(entry["type"]))
        return None

    def get_bool(self, key: str, resource: Any = None) -> bool:
        value = self._get(key, resource)
        return bool(value) if value is not None else False

    def get_integer(self, key: str, resource: Any = None) -> int:
        value = self._get(key, resource)
        return int(value) if value is not None else 0

    def get_double(self, key: str, resource: Any = None) -> float:
        value = self._get(key, resource)
        return float(value) if value is not None else 0.0

    def get_string(self, key: str, resource: Any = None) -> str:
        value = self._get(key, resource)
        return str(value) if value is not None else ""

    def _set(self, key: str, value: Any, resource: Any = None, scope: Any = None) -> bool:
        if key not in Settings.schema:
            return False
        if resource is not None and scope == SettingsScope.SettingsResourceScope:
            ignored = Settings.schema[key].get("ignore", [])
            if "SettingsResourceScope" in ignored:
                return False
            Settings.resource_values[(Settings._resource_id(resource), key)] = value
            return True
        Settings.values[key] = value
        return True

    def set_bool(self, key: str, value: bool, resource: Any = None, scope: Any = SettingsScope.SettingsAutoScope) -> bool:
        return self._set(key, bool(value), resource, scope)

    def set_integer(self, key: str, value: int, resource: Any = None, scope: Any = SettingsScope.SettingsAutoScope) -> bool:
        return self._set(key, int(value), resource, scope)

    def set_double(self, key: str, value: float, resource: Any = None, scope: Any = SettingsScope.SettingsAutoScope) -> bool:
        return self._set(key, float(value), resource, scope)

    def set_string(self, key: str, value: str, resource: Any = None, scope: Any = SettingsScope.SettingsAutoScope) -> bool:
        return self._set(key, str(value), resource, scope)

    @classmethod
    def reset_all_state(cls) -> None:
        cls.groups.clear()
        cls.schema.clear()
        cls.values.clear()
        cls.resource_values.clear()


def snapshot_resource_settings(view: Any) -> list[str]:
    """Copy the registered settings into ``view``'s resource scope, as Binary Ninja
    does during a view's initial analysis: every key whose ``ignore`` property does
    not list ``SettingsResourceScope`` gets its current user (or default) value,
    unless the view's database already carries a value for it.  Returns the keys
    copied.  Called when a non-Raw view is created and when the UI opens a file."""
    session = Settings._resource_id(view)
    if session is None:
        return []
    copied = []
    settings = Settings()
    for key, entry in sorted(Settings.schema.items()):
        if "SettingsResourceScope" in entry.get("ignore", []) or (session, key) in Settings.resource_values:
            continue
        Settings.resource_values[(session, key)] = settings._get(key)
        copied.append(key)
    return copied


# ========================================================== background tasks


class BackgroundTask:
    def __init__(self, initial_progress_text: str = "", can_cancel: bool = False, handle: Any = None) -> None:
        self._progress = initial_progress_text
        self.progress_history = [initial_progress_text]
        self._can_cancel = can_cancel
        self._cancelled = False
        self._finished = False

    @property
    def progress(self) -> str:
        return self._progress

    @progress.setter
    def progress(self, value: str) -> None:
        self._progress = str(value)
        self.progress_history.append(self._progress)

    @property
    def can_cancel(self) -> bool:
        return self._can_cancel

    @property
    def finished(self) -> bool:
        return self._finished

    @finished.setter
    def finished(self, value: bool) -> None:
        if value:
            self.finish()

    def finish(self) -> None:
        self._finished = True

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    @cancelled.setter
    def cancelled(self, value: bool) -> None:
        if value:
            self.cancel()

    def cancel(self) -> None:
        self._cancelled = True


class BackgroundTaskThread(BackgroundTask):
    """``start()`` runs ``run()`` synchronously so tests stay deterministic."""

    started: list[BackgroundTaskThread] = []
    cancel_on_start: bool | str = False
    """Test hook: tasks that can be cancelled are cancelled as soon as they start
    (when a string, only those whose initial progress text starts with it)."""

    def __init__(self, initial_progress_text: str = "", can_cancel: bool = False) -> None:
        BackgroundTask.__init__(self, initial_progress_text, can_cancel)
        self.joined = False

    def run(self) -> None:
        pass

    def start(self) -> None:
        BackgroundTaskThread.started.append(self)
        hook = BackgroundTaskThread.cancel_on_start
        if hook and self.can_cancel and (not isinstance(hook, str) or self.progress_history[0].startswith(hook)):
            self.cancel()
        try:
            self.run()
        finally:
            self.finish()

    def join(self, timeout: float | None = None) -> None:
        self.joined = True


# =============================================================== interaction

reports: list[dict[str, Any]] = []
message_boxes: list[dict[str, Any]] = []
interaction_calls: list[tuple[str, tuple[Any, ...]]] = []
_answers: dict[str, list[Any]] = {}


def queue_answers(function_name: str, *values: Any) -> None:
    """Test helper: script the next return values of an interaction function."""
    _answers.setdefault(function_name, []).extend(values)


def _answer(function_name: str, default: Any = None) -> Any:
    queue = _answers.get(function_name)
    return queue.pop(0) if queue else default


def show_plain_text_report(title: str, contents: str) -> None:
    reports.append({"kind": "text", "title": title, "contents": contents, "plaintext": contents})


def show_markdown_report(title: str, contents: str, plaintext: str = "") -> None:
    reports.append({"kind": "markdown", "title": title, "contents": contents, "plaintext": plaintext})


def show_message_box(
    title: str,
    text: str,
    buttons: MessageBoxButtonSet = MessageBoxButtonSet.OKButtonSet,
    icon: MessageBoxIcon = MessageBoxIcon.InformationIcon,
) -> MessageBoxButtonResult:
    message_boxes.append({"title": title, "text": text, "buttons": buttons, "icon": icon})
    default = MessageBoxButtonResult.OKButton if buttons == MessageBoxButtonSet.OKButtonSet else MessageBoxButtonResult.NoButton
    return _answer("show_message_box", default)


def get_text_line_input(prompt: str, title: str) -> bytes | None:
    interaction_calls.append(("get_text_line_input", (prompt, title)))
    value = _answer("get_text_line_input")
    return value.encode("utf-8") if isinstance(value, str) else value


def get_choice_input(prompt: str, title: str, choices: list[str]) -> int | None:
    interaction_calls.append(("get_choice_input", (prompt, title, list(choices))))
    return _answer("get_choice_input")


def get_large_choice_input(prompt: str, title: str, choices: list[str]) -> int | None:
    for choice in choices:
        str(choice).encode("charmap")  # the real API does this and raises the same way
    interaction_calls.append(("get_large_choice_input", (prompt, title, list(choices))))
    return _answer("get_large_choice_input")


def get_directory_name_input(prompt: str, default_name: str = "") -> str | None:
    interaction_calls.append(("get_directory_name_input", (prompt, default_name)))
    return _answer("get_directory_name_input")


def get_open_filename_input(prompt: str, ext: str = "") -> str | None:
    interaction_calls.append(("get_open_filename_input", (prompt, ext)))
    return _answer("get_open_filename_input")


def get_save_filename_input(prompt: str, ext: str = "", default_name: str = "") -> str | None:
    interaction_calls.append(("get_save_filename_input", (prompt, ext, default_name)))
    return _answer("get_save_filename_input")


# =================================================================== symbols


class Symbol:
    """Mirror of ``binaryninja.types.Symbol``."""

    def __init__(
        self,
        sym_type: Any,
        addr: int,
        short_name: str,
        full_name: str | None = None,
        raw_name: str | None = None,
        binding: Any = None,
        namespace: Any = None,
        ordinal: int = 0,
    ) -> None:
        if isinstance(sym_type, str):
            sym_type = SymbolType[sym_type]
        self.type = SymbolType(sym_type)
        self.address = int(addr)
        self.short_name = short_name
        self.full_name = short_name if full_name is None else full_name
        self.raw_name = self.full_name if raw_name is None else raw_name
        self.binding = SymbolBinding.NoBinding if binding is None else binding
        self.namespace = namespace
        self.ordinal = ordinal

    @property
    def name(self) -> str:
        return self.full_name

    def __repr__(self) -> str:
        return f"<{self.type.name}: {self.full_name!r} @ {self.address:#x}>"


# ===================================================================== views


class FakeSegment:
    def __init__(self, start: int, length: int, data_offset: int = 0, data_length: int | None = None,
                 *, readable: bool = True, writable: bool = False, executable: bool = False) -> None:
        self.start = start
        self.length = length
        self.end = start + length
        self.data_offset = data_offset
        self.data_length = length if data_length is None else data_length
        self.readable = readable
        self.writable = writable
        self.executable = executable

    def __contains__(self, addr: int) -> bool:
        return self.start <= addr < self.end


class FakeSection:
    def __init__(self, name: str, start: int, length: int,
                 semantics: SectionSemantics = SectionSemantics.DefaultSectionSemantics) -> None:
        self.name = name
        self.start = start
        self.length = length
        self.end = start + length
        self.semantics = semantics


class FakeFunction:
    def __init__(self, view: FakeBinaryView, start: int, name: str | None = None) -> None:
        self.view = view
        self.start = start
        self.name = name or f"sub_{start:x}"
        self.comments: dict[int, str] = {}


@dataclass(frozen=True)
class AnalysisProgress:
    """Mirror of ``binaryninja.binaryview.AnalysisProgress``."""

    state: AnalysisState
    count: int
    total: int


DATABASE_MAGIC = b"SQLite format 3\x00"
DATABASE_PAGE_SIZE = 4096


def sqlite_file(payload: bytes, counter: int = 1) -> bytes:
    """Bytes shaped like an SQLite database file: a valid 100-byte header (see
    https://www.sqlite.org/fileformat2.html) followed by ``payload``, padded to whole
    pages, with the page count in the header matching the length."""
    pages = max(1, -(-(100 + len(payload)) // DATABASE_PAGE_SIZE))
    words = [counter, pages, 0, 0, 1, 4, 0, 0, 1, 0, 0, 0]  # change counter .. application id
    header = (
        DATABASE_MAGIC
        + DATABASE_PAGE_SIZE.to_bytes(2, "big")
        + bytes([1, 1, 0, 64, 32, 32])
        + b"".join(word.to_bytes(4, "big") for word in words)
        + bytes(20)
        + counter.to_bytes(4, "big")  # version-valid-for == change counter: page count is valid
        + (3_046_000).to_bytes(4, "big")
    )
    body = header + payload
    return body + bytes(pages * DATABASE_PAGE_SIZE - len(body))


def database_file(payload: bytes) -> bytes:
    """Bytes of a real SQLite database (written by Python's sqlite3) holding ``payload``.

    Binary Ninja databases are SQLite files, and Autosave verifies its backups with
    SQLite, so the fake saves write databases SQLite can open and check."""
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "fake.bndb")
        connection = sqlite3.connect(path)
        try:
            connection.execute("CREATE TABLE snapshot (data BLOB)")
            connection.execute("INSERT INTO snapshot VALUES (?)", (bytes(payload),))
            connection.commit()
        finally:
            connection.close()
        with open(path, "rb") as handle:
            return handle.read()


class FakeFileMetadata:
    """File metadata with fake database saving.

    ``create_database`` and ``save_auto_snapshot`` write a deterministic file (an
    SQLite-shaped file whose payload is JSON describing every view) so tests can
    check what a backup contains.  ``saves`` records every save; ``fail_saves`` makes the next
    saves return False, ``raise_on_save`` makes them raise, and ``before_save`` is
    called right before a save writes.
    """

    _sessions = itertools.count(1)

    def __init__(self, filename: str = "", *, original_filename: str | None = None,
                 has_database: bool = False, project_file: Any = None, display_name: str | None = None) -> None:
        self.filename = filename
        self.original_filename = filename if original_filename is None else original_filename
        self._has_database = has_database
        self.modified = False
        self.analysis_changed = False
        self.session_id = next(FakeFileMetadata._sessions)
        self.project_file = project_file
        self.is_container_entry = False
        self._display_name = display_name
        self.views: dict[str, FakeBinaryView] = {}
        self.closed = False
        self.saves: list[dict[str, Any]] = []
        self.snapshots = 0
        self.fail_saves = 0
        self.raise_on_save: BaseException | None = None
        self.before_save: Callable[[FakeFileMetadata], None] | None = None
        self.save_settings: list[Any] = []
        """The ``settings`` argument of every save."""
        self.progress_reports: list[tuple[int, int]] = []

    def __repr__(self) -> str:
        return f"<FakeFileMetadata: {self.filename}>"

    @property
    def display_name(self) -> str:
        if self._display_name is not None:
            return self._display_name
        return os.path.basename(self.filename)

    @property
    def has_database(self) -> bool:
        return self._has_database

    @property
    def saved(self) -> bool:
        return not self.modified

    @property
    def raw(self) -> FakeBinaryView | None:
        return None if self.closed else self.views.get("Raw")

    @property
    def existing_views(self) -> list[str]:
        return [] if self.closed else list(self.views)

    def get_view_of_type(self, name: str) -> FakeBinaryView | None:
        return None if self.closed else self.views.get(name)

    def close(self) -> None:
        self.closed = True

    def serialize(self) -> bytes:
        payload = {
            "original": self.original_filename,
            "settings": {
                key: value for (session, key), value in sorted(Settings.resource_values.items(), key=repr)
                if session == self.session_id
            },
            "snapshot": self.snapshots,
            "views": {name: view._state() for name, view in sorted(self.views.items())},
        }
        return database_file(json.dumps(payload, sort_keys=True).encode("utf-8"))

    def _save(self, kind: str, path: str) -> bool:
        record = {"kind": kind, "path": path, "main_thread": is_main_thread(), "ok": False}
        self.saves.append(record)
        if self.before_save is not None:
            self.before_save(self)
        if self.raise_on_save is not None:
            raise self.raise_on_save
        if self.fail_saves > 0:
            self.fail_saves -= 1
            return False
        self.snapshots += 1
        with open(path, "wb") as handle:
            handle.write(self.serialize())
        self.modified = False
        record["ok"] = True
        return True

    def _progress(self, progress_func: Any) -> bool:
        if progress_func is None:
            return True
        for step in (0, 1, 2):
            self.progress_reports.append((step, 2))
            if progress_func(step, 2) is not True:
                return False
        return True

    def create_database(self, filename: str, progress_func: Any = None, settings: Any = None) -> bool:
        assert self.raw is not None, "BinaryView.create_database called when raw view is None"
        self.save_settings.append(settings)
        if not self._progress(progress_func):
            return False
        if not self._save("create", filename):
            return False
        self.filename = filename
        self._has_database = True
        return True

    def save_auto_snapshot(self, progress_func: Any = None, settings: Any = None) -> bool:
        assert self.raw is not None, "BinaryView.save_auto_snapshot called when raw view is None"
        self.save_settings.append(settings)
        if not self._has_database:
            return False
        if not self._progress(progress_func):
            return False
        return self._save("snapshot", self.filename)

    @contextlib.contextmanager
    def undoable_transaction(self) -> Iterator[None]:
        yield


class FakeBinaryView:
    """A bytearray-backed view.  Creating a non-Raw view also creates its Raw view."""

    def __init__(self, data: bytes = b"", *, file: FakeFileMetadata | None = None, view_type: str = "Raw",
                 start: int = 0, segments: Any = (), sections: Any = (), functions: Any = ()) -> None:
        self.file = file if file is not None else FakeFileMetadata()
        self.view_type = view_type
        self._data = bytearray(data)
        self.start = start
        self._segments = list(segments)
        self._sections = {section.name: section for section in sections}
        self._functions = [FakeFunction(self, addr) for addr in functions]
        self._symbols: dict[int, Symbol] = {}
        self.comments: dict[int, str] = {}
        self.metadata: dict[str, Any] = {}
        self.analysis_state = AnalysisState.IdleState
        self.analysis_count = 0
        self.analysis_total = 0
        self.file.views[view_type] = self
        if view_type != "Raw" and "Raw" not in self.file.views:
            FakeBinaryView(data, file=self.file, view_type="Raw")
        if view_type != "Raw":
            snapshot_resource_settings(self)  # the initial analysis of the view

    def __repr__(self) -> str:
        return f"<FakeBinaryView {self.view_type}: {self.file.filename}>"

    def _state(self) -> dict[str, Any]:
        return {
            "comments": {f"{addr:#x}": text for addr, text in sorted(self.comments.items())},
            "data": self._data.hex(),
            "metadata": self.metadata,
            "symbols": {f"{addr:#x}": sym.full_name for addr, sym in sorted(self._symbols.items())},
        }

    def _touch(self) -> None:
        self.file.modified = True

    # -- geometry and data -------------------------------------------------------

    @property
    def end(self) -> int:
        return self.start + len(self._data)

    @property
    def length(self) -> int:
        return len(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def read(self, addr: int, length: int) -> bytes:
        if addr < 0 or length < 0:
            raise ValueError("length and address must both be positive")
        offset = addr - self.start
        if offset < 0:
            return b""
        return bytes(self._data[offset : offset + length])

    def write(self, addr: int, data: bytes, except_on_relocation: bool = True) -> int:
        if not isinstance(data, (bytes, bytearray)):
            raise TypeError("Must be bytes or bytearray")
        offset = addr - self.start
        if offset < 0 or offset >= len(self._data):
            return 0
        count = min(len(data), len(self._data) - offset)
        self._data[offset : offset + count] = data[:count]
        if count:
            self._touch()
        return count

    @property
    def segments(self) -> list[FakeSegment]:
        return list(self._segments)

    def get_segment_at(self, addr: int) -> FakeSegment | None:
        return next((segment for segment in self._segments if addr in segment), None)

    @property
    def sections(self) -> dict[str, FakeSection]:
        return dict(self._sections)

    def get_sections_at(self, addr: int) -> list[FakeSection]:
        return [section for section in self._sections.values() if section.start <= addr < section.end]

    @property
    def functions(self) -> list[FakeFunction]:
        return list(self._functions)

    def get_functions_at(self, addr: int) -> list[FakeFunction]:
        return [function for function in self._functions if function.start == addr]

    # -- symbols, comments, metadata -----------------------------------------------

    def define_user_symbol(self, sym: Symbol) -> None:
        self._symbols[sym.address] = sym
        self._touch()

    def get_symbol_at(self, addr: int, namespace: Any = None) -> Symbol | None:
        return self._symbols.get(addr)

    @property
    def symbols(self) -> dict[str, list[Symbol]]:
        result: dict[str, list[Symbol]] = {}
        for sym in self._symbols.values():
            result.setdefault(sym.full_name, []).append(sym)
        return result

    def set_comment_at(self, addr: int, comment: str) -> None:
        if comment:
            self.comments[addr] = comment
        else:
            self.comments.pop(addr, None)
        self._touch()

    def get_comment_at(self, addr: int) -> str:
        return self.comments.get(addr, "")

    def store_metadata(self, key: str, md: Any, flags: Any = None, isAuto: Any = None) -> None:
        if not isinstance(key, str):
            raise TypeError("key must be a str")
        self.metadata[key] = md
        self._touch()

    def query_metadata(self, key: str) -> Any:
        if key not in self.metadata:
            raise KeyError(key)
        return self.metadata[key]

    def remove_metadata(self, key: str) -> None:
        self.metadata.pop(key, None)
        self._touch()

    def undoable_transaction(self) -> Any:
        return self.file.undoable_transaction()

    # -- analysis and databases ----------------------------------------------------

    @property
    def analysis_progress(self) -> AnalysisProgress:
        return AnalysisProgress(self.analysis_state, self.analysis_count, self.analysis_total)

    @property
    def modified(self) -> bool:
        return self.file.modified

    @modified.setter
    def modified(self, value: bool) -> None:
        self.file.modified = bool(value)

    @property
    def has_database(self) -> bool:
        return self.file.has_database

    def create_database(self, filename: str, progress_func: Any = None, settings: Any = None) -> bool:
        return self.file.create_database(filename, progress_func, settings)

    def save_auto_snapshot(self, progress_func: Any = None, settings: Any = None) -> bool:
        return self.file.save_auto_snapshot(progress_func, settings)

    def get_view_of_type(self, name: str) -> FakeBinaryView | None:
        return self.file.get_view_of_type(name)


class FakeProject:
    """Mirror of the parts of ``binaryninja.project.Project`` Autosave reads."""

    def __init__(self, path: str, project_id: str = "6f0c1c8e-2a54-4d6b-9a39-0d9a5b1f7c11", name: str = "Project") -> None:
        self.path = path
        self.id = project_id
        self.name = name


class FakeProjectFile:
    """Mirror of the parts of ``binaryninja.project.ProjectFile`` Autosave reads."""

    def __init__(self, project: FakeProject, name: str, file_id: str = "1d2e3f40-5a6b-4c7d-8e9f-a0b1c2d3e4f5") -> None:
        self.project = project
        self.name = name
        self.id = file_id


def open_project_database(project_dir: str, name: str = "malware.exe.bndb") -> FakeBinaryView:
    """Test helper: a database stored inside a project folder under an internal name."""
    storage = os.path.join(project_dir, "data", "4c")
    os.makedirs(storage, exist_ok=True)
    internal = os.path.join(storage, "4c9a01e2b7d34f0e")
    project = FakeProject(project_dir)
    file = FakeFileMetadata(internal, original_filename=internal, has_database=True,
                            project_file=FakeProjectFile(project, name), display_name=name)
    view = FakeBinaryView(b"\x90" * 64, file=file, view_type="PE")
    with open(internal, "wb") as handle:
        handle.write(file.serialize())
    return view


BinaryView = FakeBinaryView
FileMetadata = FakeFileMetadata
Segment = FakeSegment
Section = FakeSection


def open_binary(path: str, data: bytes = b"\x90" * 64, *, view_type: str = "PE") -> FakeBinaryView:
    """Test helper: a view of a binary on disk without a database."""
    with open(path, "wb") as handle:
        handle.write(data)
    return FakeBinaryView(data, file=FakeFileMetadata(path), view_type=view_type)


def open_database(path: str, data: bytes = b"\x90" * 64, *, view_type: str = "PE",
                  original_filename: str | None = None) -> FakeBinaryView:
    """Test helper: a view backed by a (fake) database file that exists on disk."""
    original = original_filename if original_filename is not None else path[: -len(".bndb")]
    file = FakeFileMetadata(path, original_filename=original, has_database=True)
    view = FakeBinaryView(data, file=file, view_type=view_type)
    with open(path, "wb") as handle:
        handle.write(file.serialize())
    return view


def reopen_database(path: str, *, view_type: str = "PE") -> FakeBinaryView:
    """Test helper: open a database the fake saved as a new file, the way Binary Ninja
    reads a ``.bndb`` back: the view gets the saved data, comments and metadata, and
    the file's resource scope the settings the database carries (then the usual
    first-analysis copy fills in the rest)."""
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        (blob,) = connection.execute("SELECT data FROM snapshot").fetchone()
    finally:
        connection.close()
    payload = json.loads(bytes(blob).decode("utf-8"))
    state = payload["views"][view_type]
    file = FakeFileMetadata(path, original_filename=payload["original"], has_database=True)
    for key, value in payload.get("settings", {}).items():
        Settings.resource_values[(file.session_id, key)] = value
    view = FakeBinaryView(bytes.fromhex(state["data"]), file=file, view_type=view_type)
    view.comments = {int(address, 16): text for address, text in state["comments"].items()}
    view.metadata = dict(state["metadata"])
    return view


def reset() -> None:
    """Forget every registration, setting, report and log message."""
    global run_main_thread_actions
    PluginCommand.reset()
    Settings.reset_all_state()
    BackgroundTaskThread.started.clear()
    BackgroundTaskThread.cancel_on_start = False
    reports.clear()
    message_boxes.clear()
    interaction_calls.clear()
    _answers.clear()
    log_messages.clear()
    main_thread_actions.clear()
    run_main_thread_actions = True
    _thread_state.main = False
    set_ui_enabled(True)
