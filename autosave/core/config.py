"""Autosave configuration: validation and lenient conversion of setting values.

:class:`AutosaveConfig` is always valid; constructing it with a bad value raises
:class:`ConfigError`.  :func:`coerce_config` turns arbitrary values (for example
what Binary Ninja's settings return, or anything a user typed into
``settings.json``) into a valid configuration: out-of-range numbers are clamped,
unusable values fall back to their defaults, and every correction is reported.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, fields
from types import MappingProxyType
from typing import Any, Mapping

from .errors import ConfigError, NamingError
from .naming import DEFAULT_NAMING, NamingTemplate
from .retention import RetentionPolicy
from .scheduler import SchedulerConfig

__all__ = [
    "MAX_DIRECTORY_LENGTH",
    "MIB",
    "SETTING_FIELDS",
    "USER_SCOPE_KEYS",
    "AutosaveConfig",
    "SettingField",
    "coerce_config",
    "config_field",
]

MIB = 1024 * 1024
MAX_DIRECTORY_LENGTH = 4096
_MAX_NUMBER_TEXT = 24
_SAMPLE = ("sample.exe", ".bndb", 1_700_000_000_000)


@dataclass(frozen=True)
class SettingField:
    """How one setting maps onto an :class:`AutosaveConfig` attribute."""

    key: str
    """Setting name without the ``autosave.`` prefix."""
    attribute: str
    kind: str
    """``"bool"``, ``"int"``, ``"str"`` or ``"naming"``."""
    minimum: int = 0
    maximum: int = 0


SETTING_FIELDS: tuple[SettingField, ...] = (
    SettingField("enabled", "auto_start", "bool"),
    SettingField("intervalSeconds", "interval", "int", 30, 86400),
    SettingField("maxDeferSeconds", "max_defer", "int", 0, 86400),
    SettingField("createDatabase", "create_database", "bool"),
    SettingField("trimSnapshots", "trim_snapshots", "bool"),
    SettingField("backupsEnabled", "backups_enabled", "bool"),
    SettingField("baselineBackup", "baseline_backup", "bool"),
    SettingField("backupDirectory", "backup_directory", "str"),
    SettingField("backupNaming", "naming", "naming"),
    SettingField("maxBackups", "max_backups", "int", 1, 1000),
    SettingField("keepHourly", "keep_hourly", "int", 0, 720),
    SettingField("keepDaily", "keep_daily", "int", 0, 3650),
    SettingField("maxBackupSizeMiB", "max_backup_mib", "int", 0, 1048576),
    SettingField("thoroughCheck", "thorough_check", "bool"),
)
_BY_KEY = MappingProxyType({field.key: field for field in SETTING_FIELDS})
_BY_ATTRIBUTE = MappingProxyType({field.attribute: field for field in SETTING_FIELDS})
USER_SCOPE_KEYS = frozenset(field.key for field in SETTING_FIELDS)
"""Settings read from the user's settings only, never from a project or a database:
all of them.  Binary Ninja copies every setting that does not ignore its project and
resource scopes into a file's resource scope when the file is first opened, and a
change in the user's settings then no longer reaches that file.  And a database or
project from someone else must not be able to send the backups elsewhere (a network
share, say), make them fill the disk, or turn autosaving on for itself."""


def _check_naming(text: str) -> None:
    """Raise NamingError unless the template parses and names a sample backup."""
    stem, ext, millis = _SAMPLE
    NamingTemplate(text).render_millis(stem, ext, millis)


def _directory_problem(value: str) -> str | None:
    if "\x00" in value:
        return "contains a NUL character"
    if len(value) > MAX_DIRECTORY_LENGTH:
        return f"is longer than {MAX_DIRECTORY_LENGTH} characters"
    return None


@dataclass(frozen=True)
class AutosaveConfig:
    """Validated Autosave settings (times in seconds)."""

    auto_start: bool = True
    interval: int = 300
    max_defer: int = 1800
    create_database: bool = False
    trim_snapshots: bool = False
    backups_enabled: bool = True
    baseline_backup: bool = True
    backup_directory: str = ""
    naming: str = DEFAULT_NAMING
    max_backups: int = 10
    keep_hourly: int = 24
    keep_daily: int = 7
    max_backup_mib: int = 2048
    thorough_check: bool = False

    def __post_init__(self) -> None:
        for item in SETTING_FIELDS:
            value = getattr(self, item.attribute)
            if item.kind == "bool":
                if not isinstance(value, bool):
                    raise ConfigError(f"{item.key} must be true or false")
            elif item.kind == "int":
                if isinstance(value, bool) or not isinstance(value, int):
                    raise ConfigError(f"{item.key} must be a whole number")
                if not item.minimum <= value <= item.maximum:
                    raise ConfigError(f"{item.key} must be between {item.minimum} and {item.maximum}")
                object.__setattr__(self, item.attribute, int(value))
            else:
                if not isinstance(value, str):
                    raise ConfigError(f"{item.key} must be a string")
                if item.kind == "naming":
                    try:
                        _check_naming(value)
                    except NamingError as exc:
                        raise ConfigError(f"{item.key}: {exc}") from exc
                else:
                    problem = _directory_problem(value)
                    if problem:
                        raise ConfigError(f"{item.key} {problem}")

    @property
    def max_backup_bytes(self) -> int | None:
        """The total size limit in bytes, ``None`` for no limit."""
        return None if self.max_backup_mib == 0 else self.max_backup_mib * MIB

    def scheduler_config(self) -> SchedulerConfig:
        return SchedulerConfig(
            interval=float(self.interval), max_defer=float(self.max_defer), backups=self.backups_enabled
        )

    def retention_policy(self, day_offset: int = 0) -> RetentionPolicy:
        """The retention policy; ``day_offset`` is the local UTC offset in seconds
        (days of the daily tier then start at local midnight)."""
        return RetentionPolicy(
            max_count=self.max_backups,
            max_total_bytes=self.max_backup_bytes,
            keep_hourly=self.keep_hourly,
            keep_daily=self.keep_daily,
            day_offset=day_offset,
        )

    @property
    def history_description(self) -> str:
        """How far back the kept backups reach (ignoring the size limit)."""
        parts = [f"the newest {self.max_backups} backup{'s' if self.max_backups != 1 else ''}"]
        if self.keep_hourly:
            parts.append(f"one per hour for {self.keep_hourly} hour{'s' if self.keep_hourly != 1 else ''}")
        if self.keep_daily:
            parts.append(f"one per day for {self.keep_daily} day{'s' if self.keep_daily != 1 else ''}")
        text = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
        limit = "no size limit" if self.max_backup_mib == 0 else f"at most {self.max_backup_mib} MiB in total"
        return f"{text} ({limit})"

    def template(self) -> NamingTemplate:
        return NamingTemplate(self.naming)

    def to_mapping(self) -> dict[str, Any]:
        """``{setting key: value}`` for every setting."""
        return {item.key: getattr(self, item.attribute) for item in SETTING_FIELDS}

    @classmethod
    def from_mapping(cls, values: Mapping[str, Any]) -> AutosaveConfig:
        """Strict inverse of :meth:`to_mapping`: missing keys take their defaults,
        unknown keys and bad values raise :class:`ConfigError`."""
        if not isinstance(values, Mapping):
            raise ConfigError("settings must be a mapping")
        unknown = sorted(str(key) for key in values if key not in _BY_KEY)
        if unknown:
            raise ConfigError(f"unknown settings: {', '.join(unknown)}")
        return cls(**{_BY_KEY[key].attribute: value for key, value in values.items()})


def _as_bool(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "yes", "on", "1"):
            return True
        if lowered in ("false", "no", "off", "0"):
            return False
    return None


def _as_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        return int(round(value)) if math.isfinite(value) else None
    if isinstance(value, str):
        text = value.strip()
        digits = text[1:] if text[:1] in ("+", "-") else text
        if not digits or len(text) > _MAX_NUMBER_TEXT or any(char not in "0123456789" for char in digits):
            return None
        return int(text)
    return None


def coerce_config(values: Mapping[str, Any] | None) -> tuple[AutosaveConfig, tuple[str, ...]]:
    """Build a valid configuration from arbitrary values; never raises.

    Returns the configuration and a message for every value that was clamped or
    replaced by its default.  Keys that are absent take their defaults silently;
    unknown keys are ignored.
    """
    defaults = AutosaveConfig()
    if values is None:
        return defaults, ()
    if not isinstance(values, Mapping):
        return defaults, ("settings are not a mapping; using defaults",)
    chosen: dict[str, Any] = {}
    warnings: list[str] = []
    for item in SETTING_FIELDS:
        try:
            present = item.key in values
            raw = values[item.key] if present else None
        except Exception:  # a hostile Mapping implementation
            present, raw = False, None
        if not present:
            continue
        default = getattr(defaults, item.attribute)
        if item.kind == "bool":
            value = _as_bool(raw)
            if value is None:
                warnings.append(f"{item.key}: expected true or false; using {str(default).lower()}")
                continue
        elif item.kind == "int":
            value = _as_int(raw)
            if value is None:
                warnings.append(f"{item.key}: expected a whole number; using {default}")
                continue
            if value < item.minimum:
                warnings.append(f"{item.key}: {value} is below the minimum {item.minimum}; using {item.minimum}")
                value = item.minimum
            elif value > item.maximum:
                warnings.append(f"{item.key}: {value} is above the maximum {item.maximum}; using {item.maximum}")
                value = item.maximum
        else:
            if not isinstance(raw, str):
                warnings.append(f"{item.key}: expected a string; using the default")
                continue
            value = raw
            if item.kind == "naming":
                if not value.strip():
                    continue  # empty means "use the default naming"
                try:
                    _check_naming(value)
                except NamingError as exc:
                    warnings.append(f"{item.key}: {exc}; using {DEFAULT_NAMING!r}")
                    continue
            else:
                value = value.strip()
                problem = _directory_problem(value)
                if problem:
                    warnings.append(f"{item.key} {problem}; using the default location")
                    continue
        chosen[item.attribute] = value
    return AutosaveConfig(**chosen), tuple(warnings)


def config_field(attribute: str) -> SettingField:
    """The :class:`SettingField` for an :class:`AutosaveConfig` attribute."""
    return _BY_ATTRIBUTE[attribute]


assert {item.attribute for item in SETTING_FIELDS} == {item.name for item in fields(AutosaveConfig)}
assert USER_SCOPE_KEYS == set(_BY_KEY)
