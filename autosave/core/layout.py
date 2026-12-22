"""Where backups and newly created databases go."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from typing import Callable

from .naming import _reserved_start, truncate_utf8, utf8_length

__all__ = [
    "BACKUP_DIR_SUFFIX",
    "DATABASE_EXTENSION",
    "KEY_LENGTH",
    "MAX_COMPONENT_BYTES",
    "PROJECT_BACKUP_SUFFIX",
    "ProjectLocation",
    "backup_dir_for",
    "backup_file_name",
    "default_backup_dir",
    "new_database_path",
    "path_key",
    "safe_component",
]

BACKUP_DIR_SUFFIX = ".backups"
PROJECT_BACKUP_SUFFIX = ".autosave-backups"
"""Suffix of the folder next to a project folder that holds its files' backups."""
DATABASE_EXTENSION = ".bndb"
_SAFE_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-")
_UNSAFE_NAME_CHARS = frozenset('<>:"/\\|?*')
_MAX_ID_LENGTH = 64
KEY_LENGTH = 12
"""Hex digits of the SHA-256 path key used in shared backup folders."""
MAX_COMPONENT_BYTES = 200
MAX_PATH_LENGTH = 32767


def _check_path(path: object, what: str) -> str:
    if not isinstance(path, str):
        raise TypeError(f"{what} must be a str")
    if not path or not path.strip():
        raise ValueError(f"{what} is empty")
    if "\x00" in path:
        raise ValueError(f"{what} contains a NUL character")
    if len(path) > MAX_PATH_LENGTH:
        raise ValueError(f"{what} is longer than {MAX_PATH_LENGTH} characters")
    return path


def _absolute(path: str, what: str) -> str:
    try:
        return os.path.abspath(path)
    except (OSError, ValueError) as exc:
        raise ValueError(f"{what} is not a usable path ({exc})") from exc


@dataclass(frozen=True)
class ProjectLocation:
    """Where a database that belongs to a Binary Ninja project lives.

    Project files are stored under internal names inside the project folder, so
    their backups are kept outside it (see :func:`backup_dir_for`), keyed by the
    project's and the file's ids.
    """

    project_path: str
    """The project folder."""
    project_id: str
    file_id: str

    def __post_init__(self) -> None:
        for name in ("project_path", "project_id", "file_id"):
            value = getattr(self, name)
            if not isinstance(value, str):
                raise TypeError(f"{name} must be a str")
            if not value.strip() or "\x00" in value:
                raise ValueError(f"{name} is empty or contains a NUL character")


def safe_component(text: str) -> str:
    """``text`` when it is a short, portable folder name (like a UUID), else its :func:`path_key`.

    A Windows device name (``CON``, ``nul.x``, ``COM1``) or a name ending with a
    dot (Windows drops it, so ``abc.`` would share the folder of ``abc``) is not
    portable either.
    """
    if not isinstance(text, str):
        raise TypeError("text must be a str")
    if (
        0 < len(text) <= _MAX_ID_LENGTH
        and not text.startswith(".")
        and not text.endswith(".")
        and set(text) <= _SAFE_CHARS
        and _reserved_start(text) is None
    ):
        return text
    return path_key(text)


def backup_file_name(name: str) -> str:
    """A portable database file name for naming the backups of ``name``.

    Characters that are not allowed in file names are replaced by ``_``, and
    ``.bndb`` is appended unless the name already ends with it, so the backups of
    a project file named ``malware.exe`` are called ``malware.exe.<time>.bndb``.
    """
    if not isinstance(name, str):
        raise TypeError("name must be a str")
    cleaned = "".join("_" if ord(char) < 0x20 or char in _UNSAFE_NAME_CHARS else char for char in name)
    cleaned = cleaned.strip().rstrip(". ") or "database"
    if not cleaned.lower().endswith(DATABASE_EXTENSION):
        cleaned += DATABASE_EXTENSION
    return truncate_utf8(cleaned[: -len(DATABASE_EXTENSION)], MAX_COMPONENT_BYTES) + DATABASE_EXTENSION


def _project_backup_dir(project: ProjectLocation, configured: str) -> str:
    root = os.path.normpath(_absolute(_check_path(project.project_path, "project_path"), "project_path"))
    file_folder = safe_component(project.file_id)
    if not configured:
        return os.path.join(root + PROJECT_BACKUP_SUFFIX, file_folder)
    try:
        base = os.path.expanduser(configured)
    except (OSError, ValueError, KeyError) as exc:
        raise ValueError(f"configured is not a usable path ({exc})") from exc
    if not os.path.isabs(base):
        base = os.path.join(os.path.dirname(root), base)
    return os.path.join(os.path.normpath(base), f"project-{safe_component(project.project_id)}", file_folder)


def path_key(text: str) -> str:
    """The first :data:`KEY_LENGTH` hex digits of SHA-256 over ``text`` (UTF-8)."""
    if not isinstance(text, str):
        raise TypeError("text must be a str")
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:KEY_LENGTH]


def default_backup_dir(database_path: str) -> str:
    """``<folder of the database>/<database file name>.backups``.

    A file name too long for that (over ``MAX_COMPONENT_BYTES - len(".backups")``
    UTF-8 bytes) is shortened and followed by ``-<key>``, the :func:`path_key` of
    the normalized absolute database path, so two long names that only differ at
    the end never share (or prune) each other's backups.
    """
    absolute = _absolute(_check_path(database_path, "database_path"), "database_path")
    directory, name = os.path.split(absolute)
    if not name:
        raise ValueError("database_path has no file name")
    room = MAX_COMPONENT_BYTES - len(BACKUP_DIR_SUFFIX)
    if utf8_length(name) <= room:
        return os.path.join(directory, name + BACKUP_DIR_SUFFIX)
    short = truncate_utf8(name, room - KEY_LENGTH - 1)
    return os.path.join(directory, f"{short}-{path_key(os.path.normcase(absolute))}{BACKUP_DIR_SUFFIX}")


def backup_dir_for(database_path: str, configured: str | None = "", project: ProjectLocation | None = None) -> str:
    """The folder that holds the backups of ``database_path``.

    For a database in a Binary Ninja project (``project``), the backups never go
    into the project folder, whose contents Binary Ninja manages (and may sync):
    with no ``configured`` folder they go to ``<project folder>.autosave-backups/
    <file id>``, otherwise to ``<configured>/project-<project id>/<file id>``
    (a relative configured folder is then relative to the project's parent).

    With no ``configured`` folder the backups sit next to the database (see
    :func:`default_backup_dir`).  Otherwise every database gets its own subfolder
    ``<database file name>-<key>`` of the configured folder, where ``key`` is
    :func:`path_key` of the normalized absolute database path, so databases with the
    same name in different places never share (or prune) each other's backups.  A
    relative configured folder is taken relative to the database's folder; ``~``
    expands to the home folder.
    """
    absolute = _absolute(_check_path(database_path, "database_path"), "database_path")
    if configured is None:
        configured = ""
    if not isinstance(configured, str):
        raise TypeError("configured must be a str")
    configured = configured.strip()
    if project is not None:
        if not isinstance(project, ProjectLocation):
            raise TypeError("project must be a ProjectLocation")
        if configured:
            _check_path(configured, "configured")
        return _project_backup_dir(project, configured)
    if not configured:
        return default_backup_dir(absolute)
    _check_path(configured, "configured")
    directory, name = os.path.split(absolute)
    if not name:
        raise ValueError("database_path has no file name")
    try:
        base = os.path.expanduser(configured)
    except (OSError, ValueError, KeyError) as exc:
        raise ValueError(f"configured is not a usable path ({exc})") from exc
    if not os.path.isabs(base):
        base = os.path.join(directory, base)
    folder = f"{truncate_utf8(name, MAX_COMPONENT_BYTES - KEY_LENGTH - 1)}-{path_key(os.path.normcase(absolute))}"
    return os.path.join(os.path.normpath(base), folder)


def new_database_path(original_path: object, exists: Callable[[str], bool]) -> str | None:
    """``<original_path>.bndb`` when nothing exists there yet, else ``None``.

    The database Autosave creates for a file that has none must never replace an
    existing file, so any existing entry (including a dangling link) means "no".
    ``exists(path)`` answers that (the caller passes ``os.path.lexists``; this
    module itself never touches the file system).  Inputs that are not usable
    paths, and paths that already name a database, also give ``None``.
    """
    if not isinstance(original_path, str) or not original_path.strip() or "\x00" in original_path:
        return None
    if len(original_path) > MAX_PATH_LENGTH - len(DATABASE_EXTENSION):
        return None
    if original_path.lower().endswith(DATABASE_EXTENSION):
        return None
    candidate = original_path + DATABASE_EXTENSION
    try:
        if exists(candidate):
            return None
    except (OSError, ValueError):
        return None
    return candidate
