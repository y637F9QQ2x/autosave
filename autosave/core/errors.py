"""Exception types raised on purpose by the autosave core."""

from __future__ import annotations

__all__ = [
    "AutosaveError",
    "BackupCancelled",
    "ConfigError",
    "InsufficientSpace",
    "NamingError",
    "ParseError",
    "RotationError",
    "SchedulerError",
    "VerificationError",
]


class AutosaveError(Exception):
    """Base class of every error the autosave core raises on purpose."""


class ConfigError(AutosaveError, ValueError):
    """A configuration value has the wrong type or is out of range."""


class ParseError(AutosaveError, ValueError):
    """Malformed input: a naming template, a backup file name or a timestamp."""


class NamingError(ParseError):
    """A naming template is invalid or cannot produce a valid file name."""


class RotationError(AutosaveError):
    """A backup could not be written, listed or pruned."""


class SchedulerError(AutosaveError):
    """The scheduler was driven in a way its state machine does not allow."""


class BackupCancelled(RotationError):
    """The user cancelled a backup while it was being copied."""


class InsufficientSpace(RotationError):
    """The backup folder's drive has too little free space for another copy."""


class VerificationError(RotationError):
    """A fresh copy failed its integrity check and was discarded."""
