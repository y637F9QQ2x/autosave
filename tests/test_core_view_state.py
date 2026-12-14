"""core.view_state: the per-file state kept in a file's database, read leniently."""

from __future__ import annotations

import json
import random

import pytest

from autosave.core import view_state
from autosave.core.view_state import (
    MAX_STATE_LENGTH,
    STATE_KEY,
    STATE_VERSION,
    ViewState,
    format_view_state,
    parse_view_state,
)

VALID = '{"neverAutosave": true, "version": 1}'


def test_round_trip():
    assert STATE_KEY == "autosave.state" and STATE_VERSION == 1
    assert format_view_state(ViewState(never_autosave=True)) == VALID
    assert parse_view_state(VALID) == ViewState(never_autosave=True)
    assert parse_view_state(format_view_state(ViewState())) == ViewState()
    assert format_view_state(ViewState()) == '{"neverAutosave": false, "version": 1}'
    # Unknown keys of the same version are ignored (room to grow).
    assert parse_view_state('{"later": [1, 2], "neverAutosave": true, "version": 1}').never_autosave is True


@pytest.mark.parametrize(
    "stored",
    [
        None, 0, 1, True, 1.5, b'{"neverAutosave": true, "version": 1}', bytearray(b"x"),
        {"neverAutosave": True, "version": 1}, ["x"], object(),
        "", " ", "not json", "nul\x00", "[]", "{}", "null", "true", '"text"', "1",
        '{"neverAutosave": true}',
        '{"version": 1}',
        '{"neverAutosave": true, "version": 999}',
        '{"neverAutosave": true, "version": 0}',
        '{"neverAutosave": true, "version": -1}',
        '{"neverAutosave": true, "version": true}',
        '{"neverAutosave": true, "version": 1.0}',
        '{"neverAutosave": true, "version": "1"}',
        '{"neverAutosave": true, "version": null}',
        '{"neverAutosave": "yes", "version": 1}',
        '{"neverAutosave": 1, "version": 1}',
        '{"neverAutosave": [true], "version": 1}',
        '{"neverAutosave": null, "version": 1}',
        '{"neverAutosave": true, "version": 1',
        '[{"neverAutosave": true, "version": 1}]',
        "[" * MAX_STATE_LENGTH,
        "{" * MAX_STATE_LENGTH,
        '{"a":' * 60 + "1" + "}" * 60,
        "9" * MAX_STATE_LENGTH,
        VALID + " " * (MAX_STATE_LENGTH + 1 - len(VALID)),
    ],
)
def test_anything_malformed_means_nothing_is_stored(stored):
    assert parse_view_state(stored) == ViewState()


def test_the_length_limit_is_inclusive():
    padded = VALID + " " * (MAX_STATE_LENGTH - len(VALID))
    assert len(padded) == MAX_STATE_LENGTH and parse_view_state(padded).never_autosave is True
    assert parse_view_state(padded + " ") == ViewState()


def test_oversized_texts_are_not_parsed_at_all(monkeypatch):
    """The work is bounded by MAX_STATE_LENGTH, whatever a database stores."""
    calls = []
    real = json.loads

    def counting(text):
        calls.append(len(text))
        return real(text)

    monkeypatch.setattr(view_state.json, "loads", counting)
    for size in (MAX_STATE_LENGTH + 1, 1 << 20, 32 << 20):
        assert parse_view_state("[" * size) == ViewState()
        assert parse_view_state(VALID + " " * size) == ViewState()
    assert calls == []
    assert parse_view_state(VALID).never_autosave is True and calls == [len(VALID)]


def _expected(text: str) -> bool:
    """Independent oracle: the stored text means "never autosave"."""
    if len(text) > MAX_STATE_LENGTH:
        return False
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return False
    return (
        isinstance(data, dict)
        and isinstance(data.get("version"), int)
        and not isinstance(data.get("version"), bool)
        and data.get("version") == 1
        and data.get("neverAutosave") is True
    )


def _mutate(rng: random.Random, text: str) -> str:
    data = bytearray(text.encode("utf-8"))
    for _ in range(rng.randint(1, 4)):
        kind = rng.randrange(6)
        if kind == 0 and data:  # flip a bit
            index = rng.randrange(len(data))
            data[index] ^= 1 << rng.randrange(8)
        elif kind == 1 and data:  # truncate
            del data[rng.randrange(len(data)):]
        elif kind == 2:  # insert random bytes
            index = rng.randrange(len(data) + 1)
            data[index:index] = bytes(rng.randrange(256) for _ in range(rng.randint(1, 8)))
        elif kind == 3:  # inflate: nesting or padding past the limit
            filler = rng.choice([b"[", b"{", b" ", b"9", b'"'])
            data[rng.randrange(len(data) + 1):0] = filler * rng.choice([2, 64, MAX_STATE_LENGTH, 4 * MAX_STATE_LENGTH])
        elif kind == 4:  # swap a value
            data = bytearray(
                rng.choice([text, text.replace("true", "false"), text.replace("1}", "2}"), text.replace("1}", "true}")])
                .encode("utf-8")
            )
        elif data:  # duplicate a slice
            start = rng.randrange(len(data))
            data[start:start] = data[start:start + rng.randint(1, 16)]
    return data.decode("utf-8", "replace")


def test_seeded_mutations_never_raise_and_match_the_oracle():
    rng = random.Random(0x5A7E)
    seeds = [VALID, format_view_state(ViewState()), '{"later": {"x": [1, 2, 3]}, "neverAutosave": true, "version": 1}']
    accepted = 0
    for round_number in range(3000):
        text = _mutate(rng, seeds[round_number % len(seeds)])
        state = parse_view_state(text)
        assert isinstance(state, ViewState)
        assert state.never_autosave is _expected(text), text
        accepted += state.never_autosave
    assert 0 < accepted < 3000  # both outcomes were exercised
