"""The one place where Autosave deletes files.

Autosave deletes only files it made itself, and every deletion goes through
:func:`delete_own_file`, which leaves alone anything that fails its allowlist.
The callers are:

* a backup or a restore that abandons the temporary copy it has just created,
  together with the journal files SQLite may have written next to that copy
  (names: :func:`is_temporary_name`);
* a backup that has just been written and then fails its final check, and the
  old backups the retention policy no longer keeps, which is what Keep Rolling
  Backups promises (names: those the backup naming template produces for that
  database);
* temporary copies that an interrupted earlier backup left in a backup folder
  (names: :func:`is_temporary_name`).

``tests/test_engineering_rules.py`` checks that no other module deletes files.
"""

from __future__ import annotations

import os
from typing import Callable

from ..core.errors import RotationError
from ..core.naming import TEMP_PREFIX, TEMP_SUFFIX

__all__ = ["TEMP_SIDE_SUFFIXES", "DeletionRefused", "delete_own_file", "is_temporary_name"]

TEMP_SIDE_SUFFIXES = ("-journal", "-wal", "-shm")
"""Files SQLite may create next to a temporary copy while writing it."""
_TEMP_ENDINGS = tuple(TEMP_SUFFIX + side for side in TEMP_SIDE_SUFFIXES) + (TEMP_SUFFIX,)


class DeletionRefused(RotationError):
    """A file did not pass the allowlist of :func:`delete_own_file` and was left alone."""


def is_temporary_name(name: object) -> bool:
    """Whether ``name`` is a name Autosave gives its temporary copies
    (``.autosave-<random>.tmp``) or one SQLite gives a file next to such a copy."""
    if not isinstance(name, str) or not name.startswith(TEMP_PREFIX):
        return False
    ending = next((end for end in _TEMP_ENDINGS if name.endswith(end)), None)
    return ending is not None and len(name) > len(TEMP_PREFIX) + len(ending)


def delete_own_file(path: str, folder: str, own_name: Callable[[str], bool]) -> None:
    """Delete ``path``, a file Autosave created itself, if it passes the allowlist.

    Every check must hold, or :class:`DeletionRefused` is raised and nothing is
    deleted:

    1. ``path`` is not a symbolic link;
    2. ``path`` lies directly inside ``folder`` once links are resolved;
    3. ``own_name(<file name of path>)`` is true: the name is one Autosave gives
       its own files (a temporary copy, or a backup of the database concerned).

    Errors of the file system are passed on as ``OSError``
    (``FileNotFoundError`` when the file is already gone).
    """
    if os.path.islink(path):
        raise DeletionRefused("is a link")
    parent = os.path.normcase(os.path.dirname(os.path.realpath(path)))
    if parent != os.path.normcase(os.path.realpath(folder)):
        raise DeletionRefused("is outside the backup folder")
    if not own_name(os.path.basename(path)):
        raise DeletionRefused("is not a file Autosave created")
    os.remove(path)  # the only file deletion in Autosave: see the module docstring
