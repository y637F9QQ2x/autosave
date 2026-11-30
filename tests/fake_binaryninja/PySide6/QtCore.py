"""Fake ``PySide6.QtCore`` (tests only): just ``QUrl.fromLocalFile``."""

from __future__ import annotations


class QUrl:
    def __init__(self, text: str = "") -> None:
        self._text = text

    @staticmethod
    def fromLocalFile(path: str) -> QUrl:
        url = QUrl("file:" + path)
        url.local_path = path
        return url

    def toString(self) -> str:
        return self._text
