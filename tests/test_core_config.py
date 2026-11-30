"""Configuration: strict validation, round trips and lenient coercion of settings."""

from __future__ import annotations

import dataclasses

import pytest

from autosave.core.config import (
    MIB,
    SETTING_FIELDS,
    AutosaveConfig,
    coerce_config,
    config_field,
)
from autosave.core.errors import ConfigError
from autosave.core.naming import DEFAULT_NAMING
from autosave.core.retention import RetentionPolicy
from autosave.core.scheduler import SchedulerConfig


def test_defaults():
    config = AutosaveConfig()
    assert config.auto_start is True
    assert config.interval == 300
    assert config.max_defer == 1800
    assert config.create_database is False
    assert config.backups_enabled is True
    assert config.backup_directory == ""
    assert config.naming == DEFAULT_NAMING
    assert config.max_backups == 10
    assert config.keep_hourly == 24 and config.keep_daily == 7
    assert config.max_backup_mib == 2048
    assert config.max_backup_bytes == 2048 * MIB
    assert config.trim_snapshots is False and config.thorough_check is False
    assert config.baseline_backup is True


def test_derived_objects():
    config = AutosaveConfig(interval=60, max_defer=0, backups_enabled=False, max_backups=3, max_backup_mib=0)
    assert config.scheduler_config() == SchedulerConfig(interval=60.0, max_defer=0.0, backups=False)
    assert config.retention_policy() == RetentionPolicy(max_count=3, max_total_bytes=None, keep_hourly=24, keep_daily=7)
    assert config.retention_policy(3600).day_offset == 3600
    assert config.max_backup_bytes is None
    assert config.template().text == DEFAULT_NAMING


def test_mapping_round_trip():
    config = AutosaveConfig(
        auto_start=False,
        interval=45,
        max_defer=10,
        create_database=True,
        backups_enabled=False,
        backup_directory="/tmp/bk",
        naming="{stem}_{timestamp}{ext}",
        max_backups=99,
        max_backup_mib=1,
    )
    mapping = config.to_mapping()
    assert set(mapping) == {field.key for field in SETTING_FIELDS}
    assert AutosaveConfig.from_mapping(mapping) == config
    assert AutosaveConfig.from_mapping({}) == AutosaveConfig()
    assert coerce_config(mapping) == (config, ())


@pytest.mark.parametrize(
    "values, message",
    [
        ({"intervalSeconds": 10}, "between 30 and 86400"),
        ({"intervalSeconds": 300.0}, "whole number"),
        ({"intervalSeconds": True}, "whole number"),
        ({"maxBackups": 0}, "between 1 and 1000"),
        ({"maxBackupSizeMiB": -1}, "between 0"),
        ({"enabled": 1}, "true or false"),
        ({"backupDirectory": None}, "must be a string"),
        ({"backupDirectory": "a\x00b"}, "NUL"),
        ({"backupDirectory": "x" * 5000}, "longer than"),
        ({"backupNaming": "{stem}"}, "exactly one {timestamp}"),
        ({"backupNaming": "aux.{stem}.{timestamp}"}, "reserved"),
        ({"surprise": 1}, "unknown settings: surprise"),
    ],
)
def test_strict_validation(values, message):
    with pytest.raises(ConfigError) as info:
        AutosaveConfig.from_mapping(values)
    assert message in str(info.value)


def test_from_mapping_needs_a_mapping():
    with pytest.raises(ConfigError):
        AutosaveConfig.from_mapping([("enabled", True)])  # type: ignore[arg-type]


def test_frozen():
    with pytest.raises(dataclasses.FrozenInstanceError):
        AutosaveConfig().interval = 5  # type: ignore[misc]


def test_coerce_defaults():
    assert coerce_config(None) == (AutosaveConfig(), ())
    assert coerce_config({}) == (AutosaveConfig(), ())
    config, warnings = coerce_config([1, 2, 3])  # type: ignore[arg-type]
    assert config == AutosaveConfig() and warnings == ("settings are not a mapping; using defaults",)


def test_coerce_clamps_numbers():
    config, warnings = coerce_config({"intervalSeconds": 5, "maxBackups": 5000, "maxDeferSeconds": -3})
    assert config.interval == 30 and config.max_backups == 1000 and config.max_defer == 0
    assert warnings == (
        "intervalSeconds: 5 is below the minimum 30; using 30",
        "maxDeferSeconds: -3 is below the minimum 0; using 0",
        "maxBackups: 5000 is above the maximum 1000; using 1000",
    )


@pytest.mark.parametrize(
    "raw, expected",
    [(120, 120), (120.4, 120), (120.6, 121), ("90", 90), (" +75 ", 75), ("-0", 30), (10**30, 86400), (1e300, 86400)],
)
def test_coerce_numbers(raw, expected):
    config, _ = coerce_config({"intervalSeconds": raw})
    assert config.interval == expected


@pytest.mark.parametrize("raw", ["", "abc", "1e3", "12.5", "９０", "9" * 30, None, [], {}, float("nan"), True])
def test_coerce_rejects_non_numbers(raw):
    config, warnings = coerce_config({"intervalSeconds": raw})
    assert config.interval == 300
    assert warnings == ("intervalSeconds: expected a whole number; using 300",)


@pytest.mark.parametrize(
    "raw, expected",
    [(True, True), (False, False), (1, True), (0, False), ("true", True), (" Yes ", True), ("on", True), ("1", True),
     ("FALSE", False), ("no", False), ("off", False), ("0", False)],
)
def test_coerce_booleans(raw, expected):
    config, warnings = coerce_config({"createDatabase": raw})
    assert config.create_database is expected and warnings == ()


@pytest.mark.parametrize("raw", [2, -1, "maybe", "", None, 1.0, []])
def test_coerce_rejects_non_booleans(raw):
    config, warnings = coerce_config({"createDatabase": raw})
    assert config.create_database is False
    assert warnings == ("createDatabase: expected true or false; using false",)


def test_coerce_strings():
    config, warnings = coerce_config({"backupDirectory": "  /data/backups  ", "backupNaming": "{stem}-{timestamp}"})
    assert config.backup_directory == "/data/backups"
    assert config.naming == "{stem}-{timestamp}"
    assert warnings == ()
    config, warnings = coerce_config({"backupNaming": "   "})
    assert config.naming == DEFAULT_NAMING and warnings == ()


def test_coerce_rejects_bad_strings():
    config, warnings = coerce_config(
        {"backupDirectory": 5, "backupNaming": "{stem}.{when}"}
    )
    assert config.backup_directory == "" and config.naming == DEFAULT_NAMING
    assert warnings[0] == "backupDirectory: expected a string; using the default"
    assert warnings[1].startswith("backupNaming: unknown placeholder '{when}'")
    assert warnings[1].endswith(f"using {DEFAULT_NAMING!r}")
    config, warnings = coerce_config({"backupDirectory": "a\x00b", "backupNaming": 7})
    assert config == AutosaveConfig()
    assert warnings == (
        "backupDirectory contains a NUL character; using the default location",
        "backupNaming: expected a string; using the default",
    )


def test_coerce_ignores_unknown_keys():
    assert coerce_config({"other": object(), "enabled": False}) == (AutosaveConfig(auto_start=False), ())


def test_coerce_survives_hostile_mappings():
    class Hostile(dict):
        def __contains__(self, key):
            raise RuntimeError("boom")

    class Lying(dict):
        def __contains__(self, key):
            return True

        def __getitem__(self, key):
            raise KeyError(key)

    assert coerce_config(Hostile(enabled=False)) == (AutosaveConfig(), ())
    assert coerce_config(Lying()) == (AutosaveConfig(), ())


def test_setting_fields_cover_the_configuration():
    attributes = {field.name for field in dataclasses.fields(AutosaveConfig)}
    assert {item.attribute for item in SETTING_FIELDS} == attributes
    assert len({item.key for item in SETTING_FIELDS}) == len(SETTING_FIELDS)
    assert config_field("interval").key == "intervalSeconds"
    with pytest.raises(KeyError):
        config_field("nope")
    defaults = AutosaveConfig()
    for item in SETTING_FIELDS:
        if item.kind == "int":
            assert item.minimum <= getattr(defaults, item.attribute) <= item.maximum
