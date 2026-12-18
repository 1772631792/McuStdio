"""Apply the application's dark/light theme to native Windows title bars."""

from __future__ import annotations

import ctypes
import os
import sys

from PyQt6.QtCore import QEvent, QObject, Qt
from PyQt6.QtWidgets import QApplication, QWidget

_dark_mode = False
_filter = None
_WIN_BUILD = getattr(sys.getwindowsversion(), "build", 0) if sys.platform == "win32" else 0

_DWMWA_USE_IMMERSIVE_DARK_MODE = 20
_DWMWA_USE_IMMERSIVE_DARK_MODE_BEFORE_20H1 = 19
_DWMWA_BORDER_COLOR = 34
_DWMWA_CAPTION_COLOR = 35
_DWMWA_TEXT_COLOR = 36
_DWMWA_COLOR_DEFAULT = 0xFFFFFFFF
# COLORREF values are 0x00BBGGRR: app borders #3a3a3c, caption #202022, text #f2f2f7.
_DARK_BORDER_COLOR = 0x003C3A3A
_DARK_CAPTION_COLOR = 0x00222020
_DARK_TEXT_COLOR = 0x00F7F2F2


def _dwm_set_attribute(hwnd: int, attribute: int, value: int) -> bool:
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        function = ctypes.windll.dwmapi.DwmSetWindowAttribute
        function.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint]
        function.restype = ctypes.c_long
        data = ctypes.c_uint(value)
        result = function(
            ctypes.c_void_p(hwnd),
            int(attribute),
            ctypes.cast(ctypes.byref(data), ctypes.c_void_p),
            ctypes.sizeof(data),
        )
        return result == 0
    except Exception:  # noqa: BLE001 - title bar theming must never break the UI
        return False


def _apply_to_hwnd(hwnd: int, dark: bool) -> None:
    if sys.platform != "win32" or not hwnd:
        return
    enabled = 1 if dark else 0
    if not _dwm_set_attribute(hwnd, _DWMWA_USE_IMMERSIVE_DARK_MODE, enabled):
        _dwm_set_attribute(hwnd, _DWMWA_USE_IMMERSIVE_DARK_MODE_BEFORE_20H1, enabled)
    if _WIN_BUILD >= 22000:
        if dark:
            _dwm_set_attribute(hwnd, _DWMWA_BORDER_COLOR, _DARK_BORDER_COLOR)
            _dwm_set_attribute(hwnd, _DWMWA_CAPTION_COLOR, _DARK_CAPTION_COLOR)
            _dwm_set_attribute(hwnd, _DWMWA_TEXT_COLOR, _DARK_TEXT_COLOR)
        else:
            for attribute in (_DWMWA_BORDER_COLOR, _DWMWA_CAPTION_COLOR, _DWMWA_TEXT_COLOR):
                _dwm_set_attribute(hwnd, attribute, _DWMWA_COLOR_DEFAULT)


def _has_native_titlebar(widget: QWidget) -> bool:
    if not widget.isWindow():
        return False
    flags = widget.windowFlags()
    if flags & Qt.WindowType.FramelessWindowHint:
        return False
    return widget.windowType() not in (
        Qt.WindowType.Popup,
        Qt.WindowType.ToolTip,
        Qt.WindowType.SplashScreen,
    )


def apply_window_titlebar_theme(widget: QWidget, dark: bool | None = None) -> None:
    """Apply the current dark/light title bar state to one top-level widget."""
    if sys.platform != "win32" or not isinstance(widget, QWidget):
        return
    if os.environ.get("QT_QPA_PLATFORM", "").lower() in ("offscreen", "minimal", "minimalegl"):
        return
    if not _has_native_titlebar(widget):
        return
    try:
        hwnd = int(widget.winId())
    except Exception:  # noqa: BLE001
        return
    _apply_to_hwnd(hwnd, _dark_mode if dark is None else bool(dark))


class _TitleBarThemeFilter(QObject):
    def eventFilter(self, watched, event):
        if sys.platform != "win32":
            return False
        if event.type() in (QEvent.Type.Show, QEvent.Type.WinIdChange):
            if isinstance(watched, QWidget) and _has_native_titlebar(watched):
                apply_window_titlebar_theme(watched)
        return False


def install_titlebar_theme_filter(app: QApplication | None = None) -> None:
    global _filter
    if sys.platform != "win32":
        return
    if os.environ.get("QT_QPA_PLATFORM", "").lower() in ("offscreen", "minimal", "minimalegl"):
        return
    if app is None:
        app = QApplication.instance()
    if app is None or _filter is not None:
        return
    _filter = _TitleBarThemeFilter(app)
    app.installEventFilter(_filter)


def set_titlebar_dark_mode(dark: bool) -> None:
    """Remember the desired caption mode and refresh visible top-level windows."""
    global _dark_mode
    _dark_mode = bool(dark)
    if sys.platform != "win32":
        return
    app = QApplication.instance()
    if app is None:
        return
    install_titlebar_theme_filter(app)
    for widget in app.topLevelWidgets():
        if widget.isVisible():
            apply_window_titlebar_theme(widget, _dark_mode)
