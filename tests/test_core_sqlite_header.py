"""The SQLite header parser, checked against databases written by the real SQLite library."""

from __future__ import annotations

import dataclasses
import os
import sqlite3

import pytest

from autosave.core.errors import ParseError
from autosave.core.reader import MAX_INPUT, ByteReader
from autosave.core.sqlite_header import (
    HEADER_SIZE,
    MAGIC,
    SqliteHeader,
    is_sqlite,
    parse_header,
    size_problem,
)
from autosave.storage.header_check import inspect_database_file, verify_copy


def make_database(path, *, page_size=4096, wal=False, user_version=0, application_id=0, rows=40):
    """Create a database with Python's sqlite3 module; return what SQLite reports."""
    connection = sqlite3.connect(str(path))
    try:
        connection.execute(f"PRAGMA page_size={page_size}")
        if wal:
            assert connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        connection.execute(f"PRAGMA user_version={user_version}")
        connection.execute(f"PRAGMA application_id={application_id}")
        connection.execute("CREATE TABLE t(x)")
        connection.executemany("INSERT INTO t VALUES (?)", [(b"x" * 300,) for _ in range(rows)])
        connection.commit()
        facts = {
            "page_size": connection.execute("PRAGMA page_size").fetchone()[0],
            "page_count": connection.execute("PRAGMA page_count").fetchone()[0],
            "schema_cookie": connection.execute("PRAGMA schema_version").fetchone()[0],
            "encoding": connection.execute("PRAGMA encoding").fetchone()[0],
        }
    finally:
        connection.close()
    return facts


def library_version_number() -> int:
    major, minor, patch = sqlite3.sqlite_version_info
    return major * 1_000_000 + minor * 1000 + patch


@pytest.mark.parametrize("page_size", [512, 1024, 4096, 8192, 65536])
@pytest.mark.parametrize("wal", [False, True])
def test_headers_written_by_sqlite(tmp_path, page_size, wal):
    path = tmp_path / "real.db"
    facts = make_database(path, page_size=page_size, wal=wal, user_version=42, application_id=0x0F055112)
    with open(path, "rb") as handle:
        head = handle.read(HEADER_SIZE)
    header = parse_header(head)
    assert header.page_size == facts["page_size"] == page_size
    assert header.page_count == facts["page_count"] and header.page_count_valid
    assert header.expected_size == os.path.getsize(path)
    assert header.schema_cookie == facts["schema_cookie"]
    assert facts["encoding"] == "UTF-8" and header.text_encoding == 1
    assert header.user_version == 42 and header.application_id == 0x0F055112
    assert header.schema_format == 4
    assert (header.write_version, header.read_version, header.wal_mode) == ((2, 2, True) if wal else (1, 1, False))
    assert header.sqlite_version == library_version_number()
    assert header.reserved_space == 0 and header.usable_size == page_size
    assert header.reserved_bytes == bytes(20)
    assert header.to_bytes() == head  # writing the parsed header reproduces SQLite's bytes
    assert inspect_database_file(str(path)) == header
    assert is_sqlite(head)


def test_hand_built_header_from_the_file_format_document():
    # Offsets and meanings from https://www.sqlite.org/fileformat2.html section 1.3.
    head = (
        b"SQLite format 3\x00"  # 0: magic
        + bytes.fromhex("1000")  # 16: page size 4096
        + bytes([1, 1, 0, 64, 32, 32])  # 18..23: versions, reserved space, payload fractions
        + (5).to_bytes(4, "big")  # 24: file change counter
        + (3).to_bytes(4, "big")  # 28: database size in pages
        + (0).to_bytes(4, "big") * 2  # 32, 36: freelist
        + (2).to_bytes(4, "big")  # 40: schema cookie
        + (4).to_bytes(4, "big")  # 44: schema format
        + (0).to_bytes(4, "big") * 2  # 48, 52: cache size, largest root page
        + (1).to_bytes(4, "big")  # 56: UTF-8
        + (7).to_bytes(4, "big")  # 60: user version
        + (0).to_bytes(4, "big")  # 64: incremental vacuum
        + (0x47504B47).to_bytes(4, "big")  # 68: application id "GPKG" (GeoPackage)
        + bytes(20)  # 72: reserved
        + (5).to_bytes(4, "big")  # 92: version-valid-for
        + (3_046_000).to_bytes(4, "big")  # 96: SQLITE_VERSION_NUMBER 3.46.0
    )
    header = parse_header(head)
    assert header == SqliteHeader(4096, 1, 1, 0, 5, 3, 0, 0, 2, 4, 0, 0, 1, 7, 0, 0x47504B47, 5, 3_046_000)
    assert header.expected_size == 3 * 4096
    assert header.to_bytes() == head


def test_page_size_one_means_65536():
    base = bytearray(SqliteHeader(65536, 1, 1, 0, 1, 1, 0, 0, 1, 4, 0, 0, 1, 0, 0, 0, 1, 3_046_000).to_bytes())
    assert base[16:18] == b"\x00\x01"
    assert parse_header(bytes(base)).page_size == 65536


def mutate(head: bytes, offset: int, value: bytes) -> bytes:
    return head[:offset] + value + head[offset + len(value) :]


VALID = SqliteHeader(4096, 1, 1, 0, 9, 10, 0, 0, 3, 4, 0, 0, 1, 0, 0, 0, 9, 3_046_000).to_bytes()


@pytest.mark.parametrize(
    "data, message",
    [
        (b"", "has 100 bytes"),
        (VALID[:99], "has 100 bytes"),
        (b"SQLite format 2\x00" + VALID[16:], "bad magic"),
        (mutate(VALID, 16, b"\x00\x00"), "page size 0"),
        (mutate(VALID, 16, b"\x01\x00"), "page size 256"),
        (mutate(VALID, 16, b"\x03\xe8"), "page size 1000"),
        (mutate(VALID, 16, b"\xff\xff"), "page size 65535"),
        (mutate(VALID, 16, b"\x02\x00") [:20] + b"\x30" + VALID[21:], "usable page size 464"),
        (mutate(VALID, 19, b"\x03"), "read version 3"),
        (mutate(VALID, 21, b"\x41"), "payload fractions"),
        (mutate(VALID, 22, b"\x20\x21"), "payload fractions"),
        (mutate(VALID, 44, (5).to_bytes(4, "big")), "schema format 5"),
    ],
)
def test_malformed_headers(data, message):
    with pytest.raises(ParseError) as info:
        parse_header(data)
    assert message in str(info.value)


def test_lenient_where_sqlite_is_lenient():
    # A write version above 2 only makes SQLite open the file read-only, encodings
    # are masked, and the reserved bytes are not checked: all of these still parse.
    header = parse_header(mutate(VALID, 18, b"\x07"))
    assert header.write_version == 7 and not header.wal_mode
    assert parse_header(mutate(VALID, 56, (9).to_bytes(4, "big"))).text_encoding == 9
    odd = parse_header(mutate(VALID, 72, b"\x01" * 20))
    assert odd.reserved_bytes == b"\x01" * 20 and odd.to_bytes() == mutate(VALID, 72, b"\x01" * 20)
    assert parse_header(VALID + b"trailing data is ignored") == parse_header(VALID)
    assert parse_header(bytearray(VALID)) == parse_header(memoryview(VALID))


def test_page_count_validity():
    header = parse_header(VALID)
    assert header.page_count_valid and header.expected_size == 10 * 4096
    stale = dataclasses.replace(header, version_valid_for=8)
    assert not stale.page_count_valid and stale.expected_size is None
    empty = dataclasses.replace(header, page_count=0)
    assert not empty.page_count_valid


@pytest.mark.parametrize(
    "changes",
    [
        {"page_size": 4096.0},
        {"page_size": True},
        {"write_version": 256},
        {"reserved_space": -1},
        {"page_count": 2**32},
        {"sqlite_version": -1},
        {"reserved_bytes": b"\x00" * 19},
        {"reserved_bytes": "x" * 20},
    ],
)
def test_constructed_headers_are_validated(changes):
    with pytest.raises(ParseError):
        dataclasses.replace(parse_header(VALID), **changes)


def test_inspecting_files(tmp_path):
    path = tmp_path / "real.db"
    make_database(path, page_size=1024, rows=20)
    good = path.read_bytes()
    assert inspect_database_file(str(path)).page_size == 1024
    torn = tmp_path / "torn.db"
    torn.write_bytes(good[:-1024])
    with pytest.raises(ParseError, match="header describes"):
        inspect_database_file(str(torn))
    ragged = tmp_path / "ragged.db"
    ragged.write_bytes(good + b"x")
    with pytest.raises(ParseError, match="whole number"):
        inspect_database_file(str(ragged))
    stale = tmp_path / "stale.db"
    stale.write_bytes(good[:92] + (12345).to_bytes(4, "big") + good[96:-1024])  # page count not trusted
    assert not inspect_database_file(str(stale)).page_count_valid
    with pytest.raises(OSError):
        inspect_database_file(str(tmp_path / "missing.db"))
    text = tmp_path / "notes.txt"
    text.write_text("not a database")
    with pytest.raises(ParseError):
        inspect_database_file(str(text))


def test_size_problems_are_judged_without_the_file():
    header = parse_header(VALID)
    assert header.page_count_valid
    expected = header.expected_size
    assert size_problem(header, expected) is None
    assert size_problem(header, expected + header.page_size) is None  # longer is fine: SQLite ignores the rest
    assert "header describes" in size_problem(header, expected - header.page_size)
    assert "whole number" in size_problem(header, expected + 1)
    stale = dataclasses.replace(header, version_valid_for=header.change_counter + 1)  # page count not trusted
    assert size_problem(stale, header.page_size) is None
    for bad in (-1, 1.5, True, None):
        with pytest.raises(ValueError):
            size_problem(header, bad)
    with pytest.raises(TypeError):
        size_problem(VALID, expected)


def test_verify_copy(tmp_path):
    source = tmp_path / "source.db"
    make_database(source, rows=30)
    copy = tmp_path / "copy.db"
    copy.write_bytes(source.read_bytes())
    assert verify_copy(str(source), str(copy)) is None
    copy.write_bytes(source.read_bytes()[:-4096])
    assert "header describes" in verify_copy(str(source), str(copy))
    copy.write_bytes(b"garbage")
    assert "has 100 bytes" in verify_copy(str(source), str(copy))
    assert verify_copy(str(source), str(tmp_path / "missing.db"))
    other = tmp_path / "other.bin"
    other.write_bytes(b"MZ\x90\x00 not SQLite")
    assert verify_copy(str(other), str(copy)) is None  # nothing to compare with
    assert verify_copy(str(tmp_path / "gone.db"), str(copy)) is None


def test_is_sqlite():
    assert is_sqlite(MAGIC) and is_sqlite(VALID) and is_sqlite(bytearray(VALID))
    assert not is_sqlite(MAGIC[:-1]) and not is_sqlite(b"") and not is_sqlite(None) and not is_sqlite("SQLite format 3")


# -------------------------------------------------------------------- reader


def test_byte_reader():
    reader = ByteReader(b"\x01\x02\x03\x04\x05\x06\x07")
    assert reader.size == 7 and reader.position == 0 and reader.remaining == 7
    assert reader.u8() == 1
    assert reader.u16be() == 0x0203
    assert reader.u32be() == 0x04050607
    assert reader.remaining == 0
    with pytest.raises(ParseError, match="needed 1 bytes at offset 7, only 0 left"):
        reader.u8()
    reader.seek(2)
    assert reader.read(3) == b"\x03\x04\x05"
    reader.seek(7)
    assert reader.read(0) == b""
    for bad in (-1, 8, True, 1.0):
        with pytest.raises(ParseError):
            reader.seek(bad)  # type: ignore[arg-type]
    for bad in (-1, True, None):
        with pytest.raises(ParseError):
            reader.read(bad)  # type: ignore[arg-type]


def test_byte_reader_inputs():
    data = bytearray(b"abc")
    reader = ByteReader(data)
    data[0] = 0x7A  # the reader keeps its own copy
    assert reader.read(3) == b"abc"
    assert ByteReader(memoryview(b"xy")).read(2) == b"xy"
    for bad in ("abc", None, [1, 2], 5):
        with pytest.raises(ParseError):
            ByteReader(bad)  # type: ignore[arg-type]
    with pytest.raises(ParseError, match="larger than"):
        ByteReader(bytes(MAX_INPUT + 1))
    assert ByteReader(bytes(MAX_INPUT)).size == MAX_INPUT
