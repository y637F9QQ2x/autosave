"""Bounds-checked reading of binary data.

Every read checks the remaining length first and raises :class:`ParseError`, so
malformed input can never surface as ``IndexError`` or ``struct.error``.
"""

from __future__ import annotations

from .errors import ParseError

__all__ = ["MAX_INPUT", "ByteReader"]

MAX_INPUT = 1 << 20
"""Largest buffer a reader accepts (the parsers here only look at headers)."""


class ByteReader:
    """Sequential reader over an immutable copy of ``data``."""

    __slots__ = ("_data", "_position")

    def __init__(self, data: bytes | bytearray | memoryview) -> None:
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise ParseError("binary data must be bytes")
        if len(data) > MAX_INPUT:
            raise ParseError(f"input is larger than {MAX_INPUT} bytes")
        self._data = bytes(data)
        self._position = 0

    @property
    def size(self) -> int:
        return len(self._data)

    @property
    def position(self) -> int:
        return self._position

    @property
    def remaining(self) -> int:
        return len(self._data) - self._position

    def seek(self, offset: int) -> None:
        if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= len(self._data):
            raise ParseError(f"offset {offset!r} is outside the data (0..{len(self._data)})")
        self._position = offset

    def read(self, count: int) -> bytes:
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ParseError(f"cannot read {count!r} bytes")
        if count > self.remaining:
            raise ParseError(f"needed {count} bytes at offset {self._position}, only {self.remaining} left")
        start = self._position
        self._position += count
        return self._data[start : self._position]

    def u8(self) -> int:
        return self.read(1)[0]

    def u16be(self) -> int:
        return int.from_bytes(self.read(2), "big")

    def u32be(self) -> int:
        return int.from_bytes(self.read(4), "big")
