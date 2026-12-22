"""Naming templates: parsing, rendering, matching and file-name validation."""

from __future__ import annotations

import pytest

from autosave.core.errors import NamingError, ParseError
from autosave.core.naming import (
    DEFAULT_NAMING,
    MAX_EXT_BYTES,
    MAX_NAME_BYTES,
    MAX_STEM_BYTES,
    MAX_TEMPLATE_LENGTH,
    TEMP_PREFIX,
    NamingTemplate,
    match_affixes,
    split_name,
    truncate_utf8,
    utf8_length,
    validate_file_name,
)

STAMP = 1_234_567_890_123  # 2009-02-13T23:31:30.123Z


def test_default_template_renders_and_matches():
    template = NamingTemplate(DEFAULT_NAMING)
    name = template.render_millis("sample.exe", ".bndb", STAMP)
    assert name == "sample.exe.20090213T233130.123Z.bndb"
    assert template.render("sample.exe", ".bndb", STAMP / 1000) == name
    assert template.match(name, "sample.exe", ".bndb") == STAMP
    assert template.affixes("sample.exe", ".bndb") == ("sample.exe.", ".bndb")
    assert template.parts == ((True, "stem"), (False, "."), (True, "timestamp"), (True, "ext"))
    assert template.text == DEFAULT_NAMING


def test_parse_classmethod_and_value_semantics():
    first = NamingTemplate.parse("{stem}-{timestamp}{ext}")
    second = NamingTemplate("{stem}-{timestamp}{ext}")
    assert first == second and hash(first) == hash(second)
    assert first != NamingTemplate(DEFAULT_NAMING)
    assert first != "{stem}-{timestamp}{ext}"
    assert repr(first) == "NamingTemplate('{stem}-{timestamp}{ext}')"
    with pytest.raises(AttributeError):
        first.text = "x"  # type: ignore[misc]


@pytest.mark.parametrize(
    "template, expected",
    [
        ("{stem}_{timestamp}", "db_20090213T233130.123Z"),
        ("{timestamp}-{stem}{ext}", "20090213T233130.123Z-db.bndb"),
        ("backup of {stem} ({timestamp}){ext}", "backup of db (20090213T233130.123Z).bndb"),
        ("{{{stem}}}.{timestamp}", "{db}.20090213T233130.123Z"),
        ("{stem}.{timestamp}{ext}.bak", "db.20090213T233130.123Z.bndb.bak"),
        ("{stem}{timestamp}", "db20090213T233130.123Z"),
    ],
)
def test_custom_templates(template, expected):
    parsed = NamingTemplate(template)
    assert parsed.render_millis("db", ".bndb", STAMP) == expected
    assert parsed.match(expected, "db", ".bndb") == STAMP


@pytest.mark.parametrize(
    "template, message",
    [
        ("", "empty"),
        ("{stem}{timestamp}" + "x" * MAX_TEMPLATE_LENGTH, "longer than"),
        ("{stem}.{time}", "unknown placeholder"),
        ("{stem}.{timestamp}{Ext}", "unknown placeholder"),
        ("{stem}.{timestamp}{ext", "unclosed"),
        ("{stem}.{timestamp}}", "unmatched"),
        ("{stem}", "exactly one {timestamp}"),
        ("{stem}{timestamp}{timestamp}", "exactly one {timestamp}"),
        ("{timestamp}{ext}", "exactly one {stem}"),
        ("{stem}{stem}{timestamp}", "exactly one {stem}"),
        ("{stem}{timestamp}{ext}{ext}", "at most once"),
        ("{stem}/{timestamp}", "not allowed"),
        ("{stem}\\{timestamp}", "not allowed"),
        ("{stem}:{timestamp}", "not allowed"),
        ("{stem}*{timestamp}", "not allowed"),
        ("{stem}?{timestamp}", "not allowed"),
        ('{stem}"{timestamp}', "not allowed"),
        ("{stem}<{timestamp}", "not allowed"),
        ("{stem}>{timestamp}", "not allowed"),
        ("{stem}|{timestamp}", "not allowed"),
        ("{stem}\x00{timestamp}", "not allowed"),
        ("{stem}\n{timestamp}", "not allowed"),
        ("{stem}\x7f{timestamp}", "not allowed"),
        ("{stem}\ud800{timestamp}", "not allowed"),
        ("{" + "x" * 40 + "}{stem}{timestamp}", "..."),
    ],
)
def test_invalid_templates(template, message):
    with pytest.raises(NamingError) as info:
        NamingTemplate(template)
    assert message in str(info.value)
    assert isinstance(info.value, ParseError) and isinstance(info.value, ValueError)


@pytest.mark.parametrize("value", [None, 42, b"{stem}{timestamp}", ["{stem}"]])
def test_templates_must_be_strings(value):
    with pytest.raises(NamingError):
        NamingTemplate(value)


@pytest.mark.parametrize(
    "template, stem, ext, message",
    [
        ("{stem}.{timestamp}.", "db", "", "ends with a dot"),
        ("{stem}.{timestamp} ", "db", "", "ends with a dot or a space"),
        ("aux.{stem}{timestamp}", "db", "", "reserved device name"),
        # Reserved starts written by the template itself (a stem is escaped instead, see below).
        ("CON.{stem}{timestamp}", "db", "", "reserved device name"),
        ("lpt1.{stem}.{timestamp}", "db", "", "reserved device name"),
        ("com\u00b9 .{stem}{timestamp}", "db", "", "reserved device name"),
        (TEMP_PREFIX + "{stem}{timestamp}", "x", "", "reserved for temporary files"),
        ("{stem}{timestamp}{ext}", "db", "/x", "path separator"),
        ("{stem}{timestamp}{ext}", "db", "\\x", "path separator"),
        ("{stem}{timestamp}{ext}", "d\nb", "", "control character"),
    ],
)
def test_rendering_validates_the_resulting_name(template, stem, ext, message):
    with pytest.raises(NamingError) as info:
        NamingTemplate(template).render_millis(stem, ext, STAMP)
    assert message in str(info.value)


@pytest.mark.parametrize(
    "stem, ext, prefix",
    [
        ("aux", ".bndb", "_aux."),
        ("con.exe", ".bndb", "_con.exe."),
        ("nul.sys", ".bndb", "_nul.sys."),
        ("CON", ".bndb", "_CON."),
        ("lpt1", "", "_lpt1."),
        ("com¹ ", "", "_com¹ ."),
        (TEMP_PREFIX + "x", ".bndb", "_" + TEMP_PREFIX + "x."),
    ],
)
def test_stems_that_would_start_a_refused_name_are_escaped(stem, ext, prefix):
    """A database called aux.bndb or con.exe.bndb (or a project file called CON) can be backed up too."""
    template = NamingTemplate(DEFAULT_NAMING)
    assert template.affixes(stem, ext) == (prefix, ext)
    name = template.render_millis(stem, ext, STAMP)
    assert name == prefix + "20090213T233130.123Z" + ext
    validate_file_name(name)
    assert template.match(name, stem, ext) == STAMP
    assert template.match(name[1:], stem, ext) is None  # the unescaped spelling is not one of its backups


@pytest.mark.parametrize(
    "template, stem, expected",
    [
        ("{stem}.{timestamp}{ext}", "sample.exe", "sample.exe.20090213T233130.123Z.bndb"),
        ("{stem}.{timestamp}{ext}", "auxiliary", "auxiliary.20090213T233130.123Z.bndb"),
        ("{stem}.{timestamp}{ext}", "con2", "con2.20090213T233130.123Z.bndb"),
        ("{stem}{timestamp}{ext}", "con", "con20090213T233130.123Z.bndb"),  # "con2009..." is not a device
        ("{stem}-{timestamp}{ext}", "aux", "aux-20090213T233130.123Z.bndb"),
        ("{timestamp}.{stem}{ext}", "aux", "20090213T233130.123Z.aux.bndb"),  # the stem does not start it
        ("x{stem}.{timestamp}{ext}", "con", "xcon.20090213T233130.123Z.bndb"),
        ("{stem}.{timestamp}{ext}", ".autosave", ".autosave.20090213T233130.123Z.bndb"),
    ],
)
def test_names_that_were_valid_do_not_change(template, stem, expected):
    parsed = NamingTemplate(template)
    assert parsed.render_millis(stem, ".bndb", STAMP) == expected
    assert parsed.match(expected, stem, ".bndb") == STAMP


def test_escaped_stems_stay_within_the_stem_limit():
    template = NamingTemplate(DEFAULT_NAMING)
    stem = "con." + "x" * 200
    prefix, _ = template.affixes(stem, ".bndb")
    assert prefix.startswith("_con.") and utf8_length(prefix) == MAX_STEM_BYTES + 1  # the stem, then "."
    assert template.match(template.render_millis(stem, ".bndb", STAMP), stem, ".bndb") == STAMP


@pytest.mark.parametrize(
    "template, stem, ext, expected",
    [
        ("{timestamp}_{stem}", "foo.", ".bndb", "20090213T233130.123Z_foo._"),
        ("{timestamp}-{stem}{ext}", "foo.", "", "20090213T233130.123Z-foo._"),
        ("{timestamp}-{stem}{ext}", "foo ", "", "20090213T233130.123Z-foo _"),
        ("{timestamp}-{stem}{ext}", "foo", ".", "20090213T233130.123Z-foo._"),
        ("{timestamp}-{stem}{ext}", "foo.", ".bndb", "20090213T233130.123Z-foo..bndb"),  # ext ends it
        ("{stem}.{timestamp}{ext}", "foo.", ".bndb", "foo..20090213T233130.123Z.bndb"),  # unchanged
    ],
)
def test_stems_and_extensions_that_would_end_a_name_with_a_dot_or_space_are_escaped(template, stem, ext, expected):
    """foo..bndb has the stem 'foo.': a template ending with {stem} must still name its backups."""
    from autosave.core.config import _check_naming

    _check_naming(template)  # the setting is accepted ...
    parsed = NamingTemplate(template)
    name = parsed.render_millis(stem, ext, STAMP)  # ... and the backup can be named
    assert name == expected
    validate_file_name(name)
    assert parsed.match(name, stem, ext) == STAMP


def test_escaped_trailing_values_stay_within_their_limits():
    template = NamingTemplate("{timestamp}-{stem}{ext}")
    stem = "x" * (MAX_STEM_BYTES - 2) + ".. tail"  # truncated to end in a dot
    _, suffix = template.affixes(stem, "")
    assert suffix.endswith("._") and utf8_length(suffix) == 1 + MAX_STEM_BYTES
    validate_file_name(template.render_millis(stem, "", STAMP))
    ext = "." + "y" * (MAX_EXT_BYTES - 3) + "  z"  # truncated to end in a space
    _, suffix = template.affixes("db", ext)
    assert suffix.endswith(" _") and utf8_length(suffix) == 1 + 2 + MAX_EXT_BYTES
    validate_file_name(template.render_millis("db", ext, STAMP))


def test_rendering_rejects_bad_times():
    template = NamingTemplate(DEFAULT_NAMING)
    for value in (-1, 10**20, True, 1.5):
        with pytest.raises(NamingError):
            template.render_millis("db", ".bndb", value)
    for value in (float("nan"), -5.0, "now", None):
        with pytest.raises(NamingError):
            template.render("db", ".bndb", value)


def test_long_stems_and_extensions_are_shortened_consistently():
    template = NamingTemplate(DEFAULT_NAMING)
    stem = "\u00e9" * 300  # two bytes per character in UTF-8
    ext = "." + "x" * 100
    name = template.render_millis(stem, ext, STAMP)
    assert utf8_length(name) <= MAX_NAME_BYTES
    prefix, suffix = template.affixes(stem, ext)
    assert prefix == "\u00e9" * (MAX_STEM_BYTES // 2) + "."
    assert suffix == ("." + "x" * 100)[:MAX_EXT_BYTES]
    assert template.match(name, stem, ext) == STAMP


def test_names_that_would_be_too_long_are_rejected():
    template = NamingTemplate("{stem}" + "x" * 80 + "{timestamp}" + "y" * 20 + "{ext}")
    with pytest.raises(NamingError, match="longer than 255 bytes"):
        template.render_millis("s" * MAX_STEM_BYTES, "." + "e" * 31, STAMP)


def test_match_rejects_everything_else():
    template = NamingTemplate(DEFAULT_NAMING)
    good = template.render_millis("db", ".bndb", STAMP)
    assert template.match(good, "db", ".bndb") == STAMP
    for name in [
        good + "x",
        "x" + good,
        good.replace(".bndb", ".BNDB"),
        good.replace("T", "t"),
        "db.20090213T233130.123Z.bndb-journal",
        "other.20090213T233130.123Z.bndb",
        "db.20230229T000000.000Z.bndb",  # impossible date
        "db.bndb",
        "",
        None,
        42,
    ]:
        assert template.match(name, "db", ".bndb") is None, name
    assert match_affixes(good, "db.", ".bndb") == STAMP
    assert match_affixes(good, "db.", ".bndx") is None


def test_affixes_require_strings():
    template = NamingTemplate(DEFAULT_NAMING)
    with pytest.raises(TypeError):
        template.affixes(None, ".bndb")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        template.affixes("db", 5)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "name",
    ["", ".", "..", "a/b", "a\\b", "a\x00b", "a\x1fb", "a\x7fb", "name.", "name ", "NUL", "nul.txt", "Com1.bndb",
     "LPT\u00b3", TEMP_PREFIX + "abc.tmp", "x" * 256, "\u00e9" * 128],
)
def test_validate_file_name_rejects(name):
    with pytest.raises(NamingError):
        validate_file_name(name)


@pytest.mark.parametrize(
    "name", ["a", "sample.exe.20090213T233130.123Z.bndb", "con2.txt", "COM10", "x" * 255, "\u00e9" * 127, ".hidden"]
)
def test_validate_file_name_accepts(name):
    validate_file_name(name)


def test_validate_file_name_needs_a_string():
    with pytest.raises(NamingError):
        validate_file_name(None)  # type: ignore[arg-type]


def test_truncate_utf8_never_splits_characters():
    assert truncate_utf8("abc", 10) == "abc"
    assert truncate_utf8("abc", 2) == "ab"
    assert truncate_utf8("\u00e9\u00e9", 3) == "\u00e9"
    assert truncate_utf8("\U0001f600x", 3) == ""
    assert truncate_utf8("\U0001f600x", 4) == "\U0001f600"
    assert truncate_utf8("a\ud800b", 4) == "a\ud800"  # lone surrogates count as 3 bytes
    assert truncate_utf8("", 0) == ""
    with pytest.raises(ValueError):
        truncate_utf8("abc", -1)


def test_split_name():
    assert split_name("C:/work/sample.exe.bndb") == ("sample.exe", ".bndb")
    assert split_name("sample") == ("sample", "")
    assert split_name(".bndb") == (".bndb", "")
    with pytest.raises(TypeError):
        split_name(None)  # type: ignore[arg-type]
