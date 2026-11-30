"""Fake ``PySide6.QtGui`` (tests only): ``QDesktopServices.openUrl`` records what it opens."""

from __future__ import annotations

from typing import Any


class QDesktopServices:
    opened: list[Any] = []
    succeed = True
    """Test hook: what ``openUrl`` returns."""

    @staticmethod
    def openUrl(url: Any) -> bool:
        QDesktopServices.opened.append(url)
        return QDesktopServices.succeed
