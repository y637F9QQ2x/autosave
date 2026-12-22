"""Backup file naming templates.

A template is plain text with three placeholders:

``{stem}``
    the database file name without its last extension (``sample.exe`` for
    ``sample.exe.bndb``); required exactly once,
``{ext}``
    the last extension including the dot (``.bndb``); optional, at most once,
``{timestamp}``
    the UTC time of the backup as ``YYYYMMDDTHHMMSS.mmmZ``; required exactly once.

``{{`` and ``}}`` stand for literal braces.  The template is interpreted by a small
hand-written parser, never by ``str.format``, so a template taken from user
settings cannot reach attributes or other objects.  Literal text may only contain
characters that are valid in file names on every supported platform.
"""

from __future__ import annotations

import os

from .errors import NamingError, ParseError
from .timestamps import TIMESTAMP_LENGTH, format_millis, parse_millis, to_millis

__all__ = [
    "DEFAULT_NAMING",
    "FIELDS",
    "MAX_EXT_BYTES",
    "MAX_NAME_BYTES",
    "MAX_STEM_BYTES",
    "MAX_TEMPLATE_LENGTH",
    "TEMP_PREFIX",
    "TEMP_SUFFIX",
    "NamingTemplate",
    "match_affixes",
    "split_name",
    "truncate_utf8",
    "utf8_length",
    "validate_file_name",
]

DEFAULT_NAMING = "{stem}.{timestamp}{ext}"
FIELDS = ("stem", "ext", "timestamp")
MAX_TEMPLATE_LENGTH = 128
MAX_NAME_BYTES = 255
MAX_STEM_BYTES = 120
MAX_EXT_BYTES = 32

TEMP_PREFIX = ".autosave-"
"""Prefix of the temporary files a backup is written to before it is renamed."""
TEMP_SUFFIX = ".tmp"

_FORBIDDEN = frozenset('<>:"/\\|?*')
_RESERVED = frozenset(
    ["CON", "PRN", "AUX", "NUL"]
    + [f"{device}{suffix}" for device in ("COM", "LPT") for suffix in "123456789¹²³"]
)
_STEM_ESCAPE = "_"
"""Put before a stem that would start a refused name (see :meth:`NamingTemplate.affixes`)."""


def utf8_length(text: str) -> int:
    """Length of ``text`` in UTF-8 bytes (lone surrogates count as three bytes)."""
    return len(text.encode("utf-8", "surrogatepass"))


def truncate_utf8(text: str, max_bytes: int) -> str:
    """The longest prefix of ``text`` whose UTF-8 encoding fits in ``max_bytes``."""
    if max_bytes < 0:
        raise ValueError("max_bytes must not be negative")
    if utf8_length(text) <= max_bytes:
        return text
    total = 0
    kept = []
    for char in text:
        size = utf8_length(char)
        if total + size > max_bytes:
            break
        kept.append(char)
        total += size
    return "".join(kept)


def split_name(path: str) -> tuple[str, str]:
    """``(stem, ext)`` of the last path component, as ``os.path.splitext`` splits it."""
    if not isinstance(path, str):
        raise TypeError("path must be a str")
    return os.path.splitext(os.path.basename(path))


def _literal_char_allowed(char: str) -> bool:
    code = ord(char)
    if code < 0x20 or code == 0x7F or 0xD800 <= code <= 0xDFFF:
        return False
    return char not in _FORBIDDEN


def _reserved_start(name: str) -> str | None:
    """Why a file name that starts like ``name`` is refused because of its start."""
    if name.split(".", 1)[0].rstrip(" ").upper() in _RESERVED:
        return "the file name is a reserved device name on Windows"
    if name.startswith(TEMP_PREFIX):
        return f"file names starting with {TEMP_PREFIX!r} are reserved for temporary files"
    return None


def validate_file_name(name: str) -> None:
    """Raise :class:`NamingError` unless ``name`` is one portable path component."""
    if not isinstance(name, str):
        raise NamingError("a file name must be a string")
    if not name:
        raise NamingError("the file name is empty")
    if name in (".", ".."):
        raise NamingError(f"{name!r} is not a file name")
    if "/" in name or "\\" in name:
        raise NamingError("the file name contains a path separator")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in name):
        raise NamingError("the file name contains a control character")
    if name[-1] in ". ":
        raise NamingError("the file name ends with a dot or a space")
    if utf8_length(name) > MAX_NAME_BYTES:
        raise NamingError(f"the file name is longer than {MAX_NAME_BYTES} bytes")
    problem = _reserved_start(name)
    if problem is not None:
        raise NamingError(problem)


def match_affixes(name: object, prefix: str, suffix: str) -> int | None:
    """Milliseconds encoded in ``prefix + timestamp + suffix``, or ``None``.

    Never raises: anything that is not exactly such a name gives ``None``.
    """
    if not isinstance(name, str):
        return None
    if len(name) != len(prefix) + TIMESTAMP_LENGTH + len(suffix):
        return None
    if not name.startswith(prefix) or not name.endswith(suffix):
        return None
    try:
        return parse_millis(name[len(prefix) : len(prefix) + TIMESTAMP_LENGTH])
    except ParseError:
        return None


class NamingTemplate:
    """A parsed, validated naming template.  Instances are immutable."""

    __slots__ = ("_parts", "_text")

    def __init__(self, text: str) -> None:
        parts = _parse(text)
        object.__setattr__(self, "_text", text)
        object.__setattr__(self, "_parts", parts)

    @classmethod
    def parse(cls, text: str) -> NamingTemplate:
        return cls(text)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("NamingTemplate is immutable")

    def __repr__(self) -> str:
        return f"NamingTemplate({self._text!r})"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, NamingTemplate):
            return NotImplemented
        return self._text == other._text

    def __hash__(self) -> int:
        return hash(self._text)

    @property
    def text(self) -> str:
        return self._text

    @property
    def parts(self) -> tuple[tuple[bool, str], ...]:
        """``(is_placeholder, value)`` pairs in template order."""
        return self._parts

    def affixes(self, stem: str, ext: str) -> tuple[str, str]:
        """The text before and after ``{timestamp}`` for this stem and extension.

        ``stem`` and ``ext`` are shortened to :data:`MAX_STEM_BYTES` and
        :data:`MAX_EXT_BYTES` (UTF-8) so very long database names still produce
        names within the file-system limit.  When the stem starts the name and the
        name would then be refused for how it starts (a Windows device name such
        as ``aux.`` or ``con.exe.``, or :data:`TEMP_PREFIX`), the stem is written
        as ``_<stem>``, so such databases can be backed up too.  Likewise, when the
        stem or the extension ends the name and ends with a dot or a space (stem
        ``foo.`` of ``foo..bndb``), it is written with a trailing ``_``.  Names that
        are valid as they are never change.
        """
        if not isinstance(stem, str) or not isinstance(ext, str):
            raise TypeError("stem and ext must be str")
        values = {"stem": truncate_utf8(stem, MAX_STEM_BYTES), "ext": truncate_utf8(ext, MAX_EXT_BYTES)}
        prefix, suffix, stem_first = self._join(values)
        # The timestamp follows the prefix: any one shows how the final name starts.
        if stem_first and _reserved_start(prefix + format_millis(0)) is not None:
            values["stem"] = truncate_utf8(_STEM_ESCAPE + values["stem"], MAX_STEM_BYTES)
            prefix, suffix, _ = self._join(values)
        ending = self._ending_field(values)
        if ending is not None and values[ending][-1] in ". ":
            limit = MAX_STEM_BYTES if ending == "stem" else MAX_EXT_BYTES
            values[ending] = truncate_utf8(values[ending], limit - len(_STEM_ESCAPE)) + _STEM_ESCAPE
            prefix, suffix, _ = self._join(values)
        return prefix, suffix

    def _ending_field(self, values: dict[str, str]) -> str | None:
        """The field whose (non-empty) value ends the name, or ``None``."""
        for is_field, value in reversed(self._parts):
            if not is_field:
                return None
            if value == "timestamp":
                return None
            if values[value]:
                return value
        return None

    def _join(self, values: dict[str, str]) -> tuple[str, str, bool]:
        """``(text before {timestamp}, text after it, whether the stem starts the name)``."""
        before: list[str] = []
        after: list[str] = []
        target = before
        stem_first = False
        for is_field, value in self._parts:
            if not is_field:
                target.append(value)
            elif value == "timestamp":
                target = after
            else:
                if value == "stem" and target is before and not "".join(before):
                    stem_first = True
                target.append(values[value])
        return "".join(before), "".join(after), stem_first

    def render_millis(self, stem: str, ext: str, millis: int) -> str:
        """The file name for a backup taken at ``millis`` (validated)."""
        prefix, suffix = self.affixes(stem, ext)
        try:
            stamp = format_millis(millis)
        except (TypeError, ValueError) as exc:
            raise NamingError(f"cannot name a backup: {exc}") from exc
        name = prefix + stamp + suffix
        validate_file_name(name)
        return name

    def render(self, stem: str, ext: str, timestamp: float) -> str:
        """The file name for a backup taken at ``timestamp`` (POSIX seconds)."""
        try:
            millis = to_millis(timestamp)
        except (TypeError, ValueError) as exc:
            raise NamingError(f"cannot name a backup: {exc}") from exc
        return self.render_millis(stem, ext, millis)

    def match(self, name: object, stem: str, ext: str) -> int | None:
        """Milliseconds of a backup file name made by this template, or ``None``."""
        prefix, suffix = self.affixes(stem, ext)
        return match_affixes(name, prefix, suffix)


def _describe(field: str) -> str:
    shown = field if len(field) <= 24 else field[:24] + "..."
    return repr("{" + shown + "}")


def _parse(text: object) -> tuple[tuple[bool, str], ...]:
    if not isinstance(text, str):
        raise NamingError("a naming template must be a string")
    if not text:
        raise NamingError("the naming template is empty")
    if len(text) > MAX_TEMPLATE_LENGTH:
        raise NamingError(f"the naming template is longer than {MAX_TEMPLATE_LENGTH} characters")
    parts: list[tuple[bool, str]] = []
    literal: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == "{":
            if text.startswith("{{", index):
                literal.append("{")
                index += 2
                continue
            end = text.find("}", index + 1)
            if end < 0:
                raise NamingError(f"unclosed '{{' at position {index}")
            field = text[index + 1 : end]
            if field not in FIELDS:
                raise NamingError(
                    f"unknown placeholder {_describe(field)} at position {index}; "
                    "use {stem}, {ext} or {timestamp}"
                )
            if literal:
                parts.append((False, "".join(literal)))
                literal = []
            parts.append((True, field))
            index = end + 1
        elif char == "}":
            if text.startswith("}}", index):
                literal.append("}")
                index += 2
                continue
            raise NamingError(f"unmatched '}}' at position {index}")
        else:
            if not _literal_char_allowed(char):
                raise NamingError(f"character {char!r} at position {index} is not allowed in file names")
            literal.append(char)
            index += 1
    if literal:
        parts.append((False, "".join(literal)))
    fields = [value for is_field, value in parts if is_field]
    if fields.count("timestamp") != 1:
        raise NamingError("the naming template needs exactly one {timestamp}")
    if fields.count("stem") != 1:
        raise NamingError("the naming template needs exactly one {stem}")
    if fields.count("ext") > 1:
        raise NamingError("the naming template may contain {ext} at most once")
    return tuple(parts)
