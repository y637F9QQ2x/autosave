"""The 100-byte SQLite database header, used to check backup copies.

Binary Ninja databases (``.bndb``) are SQLite databases.  A copy of one is
complete only if its header is well formed and the file is as long as the header
says.  The layout follows the SQLite file format documentation, section 1.3 "The
Database Header" (https://www.sqlite.org/fileformat2.html#the_database_header).

The checks are the ones SQLite itself applies when it opens a file, no stricter:
the magic string, a power-of-two page size from 512 to 65536, a usable page size
of at least 480 bytes, payload fractions 64/32/32, a read version of at most 2 and
a schema format of at most 4.  A copy that fails them could not be opened anyway.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, fields

from .errors import ParseError, RotationError
from .live_file import LiveFiles, read_prefix
from .reader import ByteReader

__all__ = [
    "HEADER_SIZE",
    "MAGIC",
    "SqliteHeader",
    "inspect_database_file",
    "is_sqlite",
    "parse_header",
    "verify_copy",
]

HEADER_SIZE = 100
MAGIC = b"SQLite format 3\x00"
MIN_PAGE_SIZE = 512
MAX_PAGE_SIZE = 65536
MIN_USABLE_SIZE = 480
MAX_READ_VERSION = 2
MAX_SCHEMA_FORMAT = 4
RESERVED_LENGTH = 20
_BYTE_FIELDS = ("write_version", "read_version", "reserved_space")


@dataclass(frozen=True)
class SqliteHeader:
    """The fields of the database header, as stored (unsigned integers)."""

    page_size: int
    """In bytes; the stored value 1 means 65536."""
    write_version: int
    """1 = legacy (rollback journal), 2 = WAL; above 2 SQLite opens read-only."""
    read_version: int
    reserved_space: int
    change_counter: int
    page_count: int
    """The in-header database size in pages (see :attr:`page_count_valid`)."""
    first_freelist_trunk: int
    freelist_pages: int
    schema_cookie: int
    schema_format: int
    default_cache_size: int
    largest_root_page: int
    text_encoding: int
    user_version: int
    incremental_vacuum: int
    application_id: int
    version_valid_for: int
    sqlite_version: int
    reserved_bytes: bytes = bytes(RESERVED_LENGTH)
    """Offsets 72..91, "reserved for expansion"; kept as found."""

    def __post_init__(self) -> None:
        for item in fields(self):
            value = getattr(self, item.name)
            if item.name == "reserved_bytes":
                if not isinstance(value, bytes) or len(value) != RESERVED_LENGTH:
                    raise ParseError(f"reserved_bytes must be {RESERVED_LENGTH} bytes")
            elif isinstance(value, bool) or not isinstance(value, int):
                raise ParseError(f"{item.name} must be an int")
            elif item.name in _BYTE_FIELDS:
                if not 0 <= value <= 0xFF:
                    raise ParseError(f"{item.name} does not fit in a byte")
            elif item.name != "page_size" and not 0 <= value <= 0xFFFFFFFF:
                raise ParseError(f"{item.name} does not fit in 32 bits")
        size = self.page_size
        if not MIN_PAGE_SIZE <= size <= MAX_PAGE_SIZE or size & (size - 1):
            raise ParseError(f"page size {size} is not a power of two between 512 and 65536")
        if self.usable_size < MIN_USABLE_SIZE:
            raise ParseError(f"usable page size {self.usable_size} is below {MIN_USABLE_SIZE}")
        if self.read_version > MAX_READ_VERSION:
            raise ParseError(f"read version {self.read_version} is newer than SQLite 3 can read")
        if self.schema_format > MAX_SCHEMA_FORMAT:
            raise ParseError(f"unsupported schema format {self.schema_format}")

    @property
    def wal_mode(self) -> bool:
        return self.write_version == 2 or self.read_version == 2

    @property
    def usable_size(self) -> int:
        return self.page_size - self.reserved_space

    @property
    def page_count_valid(self) -> bool:
        """SQLite trusts the stored page count only if it is non-zero and the change
        counter equals the version-valid-for number."""
        return self.page_count != 0 and self.change_counter == self.version_valid_for

    @property
    def expected_size(self) -> int | None:
        """``page_count * page_size`` when the page count is valid, else ``None``."""
        return self.page_count * self.page_size if self.page_count_valid else None

    def to_bytes(self) -> bytes:
        """The 100 header bytes (the inverse of :func:`parse_header`)."""
        stored_page_size = 1 if self.page_size == MAX_PAGE_SIZE else self.page_size
        out = bytearray(MAGIC)
        out += stored_page_size.to_bytes(2, "big")
        out += bytes([self.write_version, self.read_version, self.reserved_space, 64, 32, 32])
        for value in (
            self.change_counter,
            self.page_count,
            self.first_freelist_trunk,
            self.freelist_pages,
            self.schema_cookie,
            self.schema_format,
            self.default_cache_size,
            self.largest_root_page,
            self.text_encoding,
            self.user_version,
            self.incremental_vacuum,
            self.application_id,
        ):
            out += value.to_bytes(4, "big")
        out += self.reserved_bytes
        out += self.version_valid_for.to_bytes(4, "big")
        out += self.sqlite_version.to_bytes(4, "big")
        return bytes(out)


def is_sqlite(data: object) -> bool:
    """Whether ``data`` starts with the SQLite magic string."""
    return isinstance(data, (bytes, bytearray, memoryview)) and bytes(data[: len(MAGIC)]) == MAGIC


def parse_header(data: bytes | bytearray | memoryview) -> SqliteHeader:
    """Parse the first 100 bytes of a database file; raises :class:`ParseError`."""
    reader = ByteReader(data)
    if reader.size < HEADER_SIZE:
        raise ParseError(f"a database header has {HEADER_SIZE} bytes, got {reader.size}")
    if reader.read(len(MAGIC)) != MAGIC:
        raise ParseError("not an SQLite database (bad magic string)")
    stored_page_size = reader.u16be()
    page_size = MAX_PAGE_SIZE if stored_page_size == 1 else stored_page_size
    write_version, read_version, reserved_space = reader.u8(), reader.u8(), reader.u8()
    fractions = (reader.u8(), reader.u8(), reader.u8())
    if fractions != (64, 32, 32):
        raise ParseError(f"payload fractions must be 64, 32 and 32, not {fractions}")
    values = [reader.u32be() for _ in range(12)]
    reserved = reader.read(RESERVED_LENGTH)
    version_valid_for, sqlite_version = reader.u32be(), reader.u32be()
    return SqliteHeader(
        page_size, write_version, read_version, reserved_space, *values, version_valid_for, sqlite_version, reserved
    )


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
    if size % header.page_size:
        raise ParseError(f"its size ({size} bytes) is not a whole number of {header.page_size}-byte pages")
    expected = header.expected_size
    if expected is not None and size < expected:
        raise ParseError(f"it is {size} bytes long, but its header describes {expected} bytes")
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
