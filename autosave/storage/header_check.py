"""Checking that a database file on disk is a complete SQLite database.

The header is parsed and judged by :mod:`..core.sqlite_header`; this module only
reads the file.
"""

from __future__ import annotations

import os

from ..core.errors import ParseError, RotationError
from ..core.sqlite_header import HEADER_SIZE, MAGIC, SqliteHeader, is_sqlite, parse_header, size_problem
from .live_file import LiveFiles, read_prefix

__all__ = ["inspect_database_file", "verify_copy"]


def inspect_database_file(path: str) -> SqliteHeader:
    """Check that the file at ``path`` is a complete SQLite database file.

    The header must parse, the file size must be a whole number of pages, and the
    file must not be shorter than the page count of a valid header says.  Raises
    :class:`ParseError` (or ``OSError`` when the file cannot be read).
    """
    size = os.path.getsize(path)
    with open(path, "rb") as handle:
        head = handle.read(HEADER_SIZE)
    header = parse_header(head)
    problem = size_problem(header, size)
    if problem is not None:
        raise ParseError(problem)
    return header


def verify_copy(source_path: str, copy_path: str, *, live: LiveFiles | None = None) -> str | None:
    """Why ``copy_path`` is not a complete copy of the database at ``source_path``.

    ``None`` means the copy looks complete, or that the source is not an SQLite
    database (then there is nothing to check against).  ``live`` reads the source
    when Binary Ninja has it open (see :mod:`.live_file`).
    """
    try:
        if not is_sqlite(read_prefix(source_path, len(MAGIC), live)):
            return None
    except (OSError, RotationError):
        return None
    try:
        inspect_database_file(copy_path)
    except ParseError as exc:
        return str(exc)
    except OSError as exc:
        return exc.strerror or str(exc) or type(exc).__name__
    return None
