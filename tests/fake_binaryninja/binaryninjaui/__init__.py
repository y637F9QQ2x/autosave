"""Fake ``binaryninjaui``: the UIContext notification plumbing Autosave uses.

Like the real module it refuses to load in a headless session.  The ``simulate_*``
helpers play the notifications the real UI sends when a file is opened, a view
changes or a file is closed.
"""

from __future__ import annotations

from typing import Any

import binaryninja

if not binaryninja.core_ui_enabled():
    raise binaryninja.UIPluginInHeadlessError("the fake binaryninjaui is only available with the user interface")

FAKE = True


class UIContextNotification:
    """Base class with the default (do-nothing) handlers of the real class."""

    def __init__(self) -> None:
        pass

    def OnContextOpen(self, context: Any) -> None:
        pass

    def OnContextClose(self, context: Any) -> None:
        pass

    def OnBeforeOpenDatabase(self, context: Any, metadata: Any) -> bool:
        return True

    def OnAfterOpenDatabase(self, context: Any, metadata: Any, data: Any) -> bool:
        return True

    def OnBeforeOpenFile(self, context: Any, file: Any) -> bool:
        return True

    def OnAfterOpenFile(self, context: Any, file: Any, frame: Any) -> None:
        pass

    def OnBeforeSaveFile(self, context: Any, file: Any, frame: Any) -> bool:
        return True

    def OnAfterSaveFile(self, context: Any, file: Any, frame: Any) -> None:
        pass

    def OnBeforeCloseFile(self, context: Any, file: Any, frame: Any) -> bool:
        return True

    def OnAfterCloseFile(self, context: Any, file: Any, frame: Any) -> None:
        pass

    def OnViewChange(self, context: Any, frame: Any, type: Any) -> None:
        pass

    def OnAddressChange(self, context: Any, frame: Any, view: Any, location: Any) -> None:
        pass


class FileContext:
    def __init__(self, metadata: Any) -> None:
        self._metadata = metadata
        self._frames: list[ViewFrame] = []

    def getMetadata(self) -> Any:
        return self._metadata

    def getFilename(self) -> str:
        return self._metadata.filename

    def getCurrentViewFrame(self) -> ViewFrame | None:
        return self._frames[-1] if self._frames else None


class ViewFrame:
    def __init__(self, view: Any, file: FileContext) -> None:
        self._view = view
        self._file = file
        file._frames.append(self)

    def getCurrentBinaryView(self) -> Any:
        return self._view

    def getFileContext(self) -> FileContext:
        return self._file


class UIContext:
    _notifications: list[UIContextNotification] = []
    opened: list[str] = []
    """Paths passed to ``openFilename``."""
    active: bool = True
    """Test hook: whether ``activeContext()`` returns a context."""

    @staticmethod
    def activeContext() -> UIContext | None:
        return _CONTEXT if UIContext.active else None

    def openFilename(self, path: str, openOptions: bool = False) -> bool:
        UIContext.opened.append(path)
        return True

    @staticmethod
    def registerNotification(notification: UIContextNotification) -> None:
        UIContext._notifications.append(notification)

    @staticmethod
    def unregisterNotification(notification: UIContextNotification) -> None:
        if notification in UIContext._notifications:
            UIContext._notifications.remove(notification)


_CONTEXT = UIContext()


def notifications() -> list[UIContextNotification]:
    return list(UIContext._notifications)


def simulate_open(view: Any) -> tuple[FileContext, ViewFrame]:
    """The UI opens ``view``: its initial analysis copies the settings into its
    resource scope (see ``binaryninja.snapshot_resource_settings``), then the
    open notification is sent."""
    binaryninja.snapshot_resource_settings(view)
    file = FileContext(view.file)
    frame = ViewFrame(view, file)
    for notification in notifications():
        notification.OnAfterOpenFile(_CONTEXT, file, frame)
    return file, frame


def simulate_activity(frame: ViewFrame) -> None:
    for notification in notifications():
        notification.OnViewChange(_CONTEXT, frame, "Linear:PE")
        notification.OnAddressChange(_CONTEXT, frame, None, None)


def simulate_save(file: FileContext, frame: ViewFrame | None) -> None:
    """The user saved with File > Save: the database is written, then the notification is sent."""
    for notification in notifications():
        notification.OnBeforeSaveFile(_CONTEXT, file, frame)
    view = frame.getCurrentBinaryView() if frame is not None else None
    if view is not None:
        view.file.save_auto_snapshot()
    for notification in notifications():
        notification.OnAfterSaveFile(_CONTEXT, file, frame)


def simulate_before_close(file: FileContext, frame: ViewFrame | None) -> list[Any]:
    return [notification.OnBeforeCloseFile(_CONTEXT, file, frame) for notification in notifications()]


def simulate_after_close(file: FileContext, frame: ViewFrame | None) -> None:
    file.getMetadata().close()
    for notification in notifications():
        notification.OnAfterCloseFile(_CONTEXT, file, frame)


def reset() -> None:
    UIContext._notifications.clear()
    UIContext.opened.clear()
    UIContext.active = True
