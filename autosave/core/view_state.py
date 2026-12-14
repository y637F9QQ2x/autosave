"""Autosave's own state for one file, kept in the file's database.

Binary Ninja keeps it as the view's ``autosave.state`` metadata: a short JSON text
with a version, such as ``{"neverAutosave": true, "version": 1}``.  It comes from
the database, so it is read leniently: anything that is not a well-formed state of
the current version (missing, not text, too long, not JSON, wrong types, another
version) means "nothing stored", and reading it never raises.  A database can use
it only to keep itself from being autosaved, never to turn autosaving on.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

__all__ = ["MAX_STATE_LENGTH", "STATE_KEY", "STATE_VERSION", "ViewState", "format_view_state", "parse_view_state"]

STATE_KEY = "autosave.state"
"""The metadata key of the state."""
STATE_VERSION = 1
MAX_STATE_LENGTH = 256
"""Longer texts are not parsed at all (a valid state is about 40 characters).  This
also keeps the JSON nesting far below Python's recursion limit."""


@dataclass(frozen=True)
class ViewState:
    """What Autosave stored for one file."""

    never_autosave: bool = False
    """Disable for This File was chosen for later openings as well."""


def parse_view_state(value: object) -> ViewState:
    """The state stored as ``value``; the default state for anything malformed."""
    if not isinstance(value, str) or len(value) > MAX_STATE_LENGTH:
        return ViewState()
    try:
        data = json.loads(value)
    except (ValueError, RecursionError):
        return ViewState()
    if not isinstance(data, dict):
        return ViewState()
    version = data.get("version")
    if type(version) is not int or version != STATE_VERSION:
        return ViewState()
    return ViewState(never_autosave=data.get("neverAutosave") is True)


def format_view_state(state: ViewState) -> str:
    """The text stored for ``state`` (read back by :func:`parse_view_state`)."""
    return json.dumps({"neverAutosave": bool(state.never_autosave), "version": STATE_VERSION}, sort_keys=True)
