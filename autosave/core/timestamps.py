"""UTC timestamps for backup file names.

Backups carry an ISO 8601 basic-format UTC timestamp with millisecond precision,
for example ``20261129T173045.123Z``.  The text has a fixed length, sorts in time
order and only uses characters that are valid in file names on Windows, macOS and
Linux.  Internally times are integer milliseconds since the Unix epoch, which keeps
formatting and parsing exact (no floating-point drift on round trips).
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

from .errors import ParseError

__all__ = [
    "MAX_MILLIS",
    "MIN_MILLIS",
    "TIMESTAMP_LENGTH",
    "format_millis",
    "format_timestamp",
    "parse_millis",
    "parse_timestamp",
    "to_millis",
]

TIMESTAMP_LENGTH = 20
"""Length of every formatted timestamp (``YYYYMMDDTHHMMSS.mmmZ``)."""

MIN_MILLIS = 0
"""1970-01-01T00:00:00.000Z"""

MAX_MILLIS = 253_402_300_799_999
"""9999-12-31T23:59:59.999Z"""

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_DIGITS = frozenset("0123456789")
_LAYOUT = "DDDDDDDDTDDDDDD.DDDZ"  # D = ASCII digit, anything else is literal


def to_millis(timestamp: float) -> int:
    """Convert POSIX seconds to integer milliseconds (rounded to the nearest one).

    Raises ``TypeError`` for non-numbers and ``ValueError`` for values that are not
    finite or lie outside 1970-01-01 .. 9999-12-31 (UTC).
    """
    if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)):
        raise TypeError("a timestamp must be a number of seconds")
    if isinstance(timestamp, int):
        if not MIN_MILLIS <= timestamp * 1000 <= MAX_MILLIS:
            raise ValueError("timestamp is outside 1970-01-01 .. 9999-12-31")
        return timestamp * 1000
    if not math.isfinite(timestamp):
        raise ValueError("timestamp must be finite")
    # A coarse check first so huge values cannot overflow to infinity when scaled;
    # the exact check happens after rounding.
    if not -1.0 <= timestamp <= MAX_MILLIS / 1000 + 1.0:
        raise ValueError("timestamp is outside 1970-01-01 .. 9999-12-31")
    millis = round(timestamp * 1000)
    if not MIN_MILLIS <= millis <= MAX_MILLIS:
        raise ValueError("timestamp is outside 1970-01-01 .. 9999-12-31")
    return millis


def format_millis(millis: int) -> str:
    """Format integer milliseconds since the epoch as ``YYYYMMDDTHHMMSS.mmmZ``."""
    if isinstance(millis, bool) or not isinstance(millis, int):
        raise TypeError("milliseconds must be an int")
    if not MIN_MILLIS <= millis <= MAX_MILLIS:
        raise ValueError("milliseconds are outside 1970-01-01 .. 9999-12-31")
    seconds, fraction = divmod(millis, 1000)
    moment = _EPOCH + timedelta(seconds=seconds)
    return (
        f"{moment.year:04d}{moment.month:02d}{moment.day:02d}"
        f"T{moment.hour:02d}{moment.minute:02d}{moment.second:02d}.{fraction:03d}Z"
    )


def format_timestamp(timestamp: float) -> str:
    """Format POSIX seconds (rounded to milliseconds)."""
    return format_millis(to_millis(timestamp))


def parse_millis(text: str) -> int:
    """Parse ``YYYYMMDDTHHMMSS.mmmZ`` into milliseconds since the epoch.

    Only ASCII digits are accepted (``int()`` would also take other Unicode
    digits), the calendar date must exist and the time must not lie before 1970.
    Every malformed input raises :class:`ParseError`.
    """
    if not isinstance(text, str):
        raise ParseError("a timestamp must be a string")
    if len(text) != TIMESTAMP_LENGTH:
        raise ParseError(f"a timestamp has exactly {TIMESTAMP_LENGTH} characters")
    for position, (char, expected) in enumerate(zip(text, _LAYOUT)):
        if expected == "D":
            if char not in _DIGITS:
                raise ParseError(f"timestamp character {position} must be a digit")
        elif char != expected:
            raise ParseError(f"timestamp character {position} must be {expected!r}")
    year, month, day = int(text[0:4]), int(text[4:6]), int(text[6:8])
    hour, minute, second = int(text[9:11]), int(text[11:13]), int(text[13:15])
    fraction = int(text[16:19])
    try:
        moment = datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)
    except ValueError as exc:
        raise ParseError(f"timestamp {text!r} is not a valid date and time") from exc
    if moment < _EPOCH:
        raise ParseError(f"timestamp {text!r} lies before 1970")
    seconds = (moment - _EPOCH) // timedelta(seconds=1)
    return seconds * 1000 + fraction


def parse_timestamp(text: str) -> float:
    """Parse a formatted timestamp into POSIX seconds."""
    return parse_millis(text) / 1000
