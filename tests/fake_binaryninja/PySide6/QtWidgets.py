"""Fake ``PySide6.QtWidgets`` (tests only)."""

from __future__ import annotations

from typing import Any


class QApplication:
    modal_widget: Any = None
    """Test hook: what ``activeModalWidget()`` returns."""

    @staticmethod
    def activeModalWidget() -> Any:
        return QApplication.modal_widget
