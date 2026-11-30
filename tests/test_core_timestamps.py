"""UTC timestamps in backup names: known answers, rounding, strict parsing."""

from __future__ import annotations

import math

import pytest

from autosave.core.errors import ParseError
from autosave.core.timestamps import (
    MAX_MILLIS,
    MIN_MILLIS,
    TIMESTAMP_LENGTH,
    format_millis,
    format_timestamp,
    parse_millis,
    parse_timestamp,
    to_millis,
)

# Well-known POSIX times (RFC 3339 / Year-2038 references); every one of them can be
# checked with `date -u -d @<seconds>`.
KNOWN = [
    (0, "19700101T000000.000Z"),  # the Unix epoch
    (946_684_800, "20000101T000000.000Z"),  # Y2K
    (951_782_400, "20000229T000000.000Z"),  # 2000 is a leap year (divisible by 400)
    (1_000_000_000, "20010909T014640.000Z"),  # the "billennium"
    (1_234_567_890, "20090213T233130.000Z"),
    (1_700_000_000, "20231114T221320.000Z"),
    (2_147_483_647, "20380119T031407.000Z"),  # largest signed 32-bit time_t
    (4_102_444_800, "21000101T000000.000Z"),
    (253_402_300_799, "99991231T235959.000Z"),  # the last second of year 9999
]


@pytest.mark.parametrize("seconds, text", KNOWN)
def test_known_answers(seconds, text):
    assert format_timestamp(seconds) == text
    assert format_millis(seconds * 1000) == text
    assert parse_millis(text) == seconds * 1000
    assert parse_timestamp(text) == float(seconds)
    assert len(text) == TIMESTAMP_LENGTH


def test_milliseconds_are_kept_exactly():
    assert format_millis(1_234_567_890_123) == "20090213T233130.123Z"
    assert format_timestamp(1_234_567_890.123) == "20090213T233130.123Z"
    assert parse_millis("20090213T233130.123Z") == 1_234_567_890_123
    assert parse_timestamp("20090213T233130.999Z") == 1_234_567_890.999
    assert format_millis(MAX_MILLIS) == "99991231T235959.999Z"
    assert format_millis(MIN_MILLIS) == "19700101T000000.000Z"


def test_to_millis_rounds_to_the_nearest_millisecond():
    assert to_millis(1.0004) == 1000
    assert to_millis(1.0006) == 1001
    assert to_millis(1_234_567_890.123) == 1_234_567_890_123
    assert to_millis(-0.0004) == 0  # rounds to the epoch, not before it
    assert to_millis(7) == 7000
    assert isinstance(to_millis(1.5), int)


@pytest.mark.parametrize("value", [True, False, "1", None, [1], 1j])
def test_to_millis_rejects_non_numbers(value):
    with pytest.raises(TypeError):
        to_millis(value)


@pytest.mark.parametrize(
    "value", [math.nan, math.inf, -math.inf, -1.0, -1, 253_402_300_800, 1e300, 10**400, MAX_MILLIS / 1000 + 1]
)
def test_to_millis_rejects_values_out_of_range(value):
    with pytest.raises(ValueError):
        to_millis(value)


def test_rounding_cannot_step_past_the_last_millisecond():
    # 253402300799.9995 s is exactly half-way: round-half-even goes up, past 9999-12-31.
    with pytest.raises(ValueError):
        to_millis(253_402_300_799.9995)
    assert to_millis(253_402_300_799.999) == MAX_MILLIS


@pytest.mark.parametrize("value", [1.5, True, "0", None])
def test_format_millis_needs_an_int(value):
    with pytest.raises(TypeError):
        format_millis(value)


@pytest.mark.parametrize("value", [-1, MAX_MILLIS + 1, 10**30])
def test_format_millis_range(value):
    with pytest.raises(ValueError):
        format_millis(value)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "20261129T173045.123",  # too short
        "20261129T173045.123ZZ",  # too long
        "20261129t173045.123Z",  # lower-case separators
        "20261129T173045.123z",
        "20261129 173045.123Z",
        "20261129T173045,123Z",
        "2026112xT173045.123Z",
        "２０２６" + "1129T173045.123Z",  # full-width digits that int() accepts
        "٢٠٢٦" + "1129T173045.123Z",  # Arabic-Indic digits
        "20230229T000000.000Z",  # 2023 is not a leap year
        "21000229T000000.000Z",  # 2100 is not a leap year either
        "20261301T000000.000Z",  # month 13
        "20260001T000000.000Z",  # month 0
        "20261100T000000.000Z",  # day 0
        "20261131T000000.000Z",  # 31 November
        "20261129T240000.000Z",  # hour 24
        "20261129T236000.000Z",  # minute 60
        "20261129T235960.000Z",  # second 60 (no leap seconds)
        "19691231T235959.999Z",  # before the epoch
        "00000101T000000.000Z",  # year 0
    ],
)
def test_parse_rejects_malformed_timestamps(text):
    with pytest.raises(ParseError):
        parse_millis(text)


@pytest.mark.parametrize("value", [None, 20261129, b"20261129T173045.123Z", ["x"]])
def test_parse_rejects_non_strings(value):
    with pytest.raises(ParseError):
        parse_millis(value)


def test_parse_accepts_leap_days_of_leap_years():
    assert parse_timestamp("20240229T120000.000Z") == 1_709_208_000.0
    assert parse_timestamp("20000229T000000.000Z") == 951_782_400.0


def test_formatting_sorts_in_time_order():
    values = [0, 1, 999, 1000, 59_999, 86_400_000, 1_234_567_890_123, MAX_MILLIS]
    texts = [format_millis(value) for value in values]
    assert texts == sorted(texts)
