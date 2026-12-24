"""Process-isolated desktop lifecycle helpers for MusicDL Soundtrack.

All Windows identity names are scoped to MusicDL and intentionally differ from
the SteamEYA project.  The coordinator only governs instances of this app; it
never enumerates, signals, or terminates processes belonging to other apps.
"""
from __future__ import annotations

import ctypes
import logging
import os
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Callable


APP_USER_MODEL_ID = "MusicDL.KittyMusic.Soundtrack.v1"
INSTANCE_MUTEX_NAME = r"Local\MusicDL.KittyMusic.Soundtrack.MainInstance.v1"
ACTIVATION_EVENT_NAME = r"Local\MusicDL.KittyMusic.Soundtrack.ActivateExisting.v1"

TRAY_TOOLTIP = "MusicDL · Kitty的音乐站"
TRAY_SHOW_TEXT = "显示 Kitty的音乐站"
TRAY_EXIT_TEXT = "退出 MusicDL"

ERROR_ALREADY_EXISTS = 183
ERROR_FILE_NOT_FOUND = 2
SYNCHRONIZE = 0x00100000
EVENT_MODIFY_STATE = 0x0002
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 258
ASFW_ANY = -1


class SingleInstanceCoordinator:
    """Own a namespaced mutex and wake the first instance on later launches."""

    def __init__(
        self,
        mutex_name: str = INSTANCE_MUTEX_NAME,
        activation_event_name: str = ACTIVATION_EVENT_NAME,
    ) -> None:
        self._mutex_name = mutex_name
        self._activation_event_name = activation_event_name
        self._mutex_handle: int | None = None
        self._activation_event: int | None = None
        self._acquired = False
        self._stop = threading.Event()
        self._listener: threading.Thread | None = None
        self._activation_handler: Callable[[], None] | None = None
        self._disposed = False

        if os.name == "nt":
            self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            self._user32 = ctypes.WinDLL("user32", use_last_error=True)
            self._configure_win32()
        else:
            self._kernel32 = None
            self._user32 = None

    def _configure_win32(self) -> None:
        assert self._kernel32 is not None and self._user32 is not None
        k32 = self._kernel32
        k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        k32.CreateMutexW.restype = wintypes.HANDLE
        k32.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
        k32.CreateEventW.restype = wintypes.HANDLE
        k32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        k32.OpenEventW.restype = wintypes.HANDLE
        k32.SetEvent.argtypes = [wintypes.HANDLE]
        k32.SetEvent.restype = wintypes.BOOL
        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.WaitForSingleObject.restype = wintypes.DWORD
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        self._user32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
        self._user32.AllowSetForegroundWindow.restype = wintypes.BOOL

    def acquire(self) -> bool:
        """Return True only for the first running instance of this app."""
        if os.name != "nt":
            self._acquired = True
            return True
        if self._disposed:
            raise RuntimeError("single-instance coordinator is already disposed")
        assert self._kernel32 is not None

        ctypes.set_last_error(0)
        mutex = self._kernel32.CreateMutexW(None, False, self._mutex_name)
        if not mutex:
            raise ctypes.WinError(ctypes.get_last_error())
        if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
            self._kernel32.CloseHandle(mutex)
            return False

        event = self._kernel32.CreateEventW(None, False, False, self._activation_event_name)
        if not event:
            error = ctypes.get_last_error()
            self._kernel32.CloseHandle(mutex)
            raise ctypes.WinError(error)

        self._mutex_handle = int(mutex)
        self._activation_event = int(event)
        self._acquired = True
        return True

    def signal_existing(self) -> bool:
        """Ask the active primary instance to show its window and return.

        Only the MusicDL activation event is opened; this never discovers or
        touches processes from other applications.
        """
        if os.name != "nt":
            return False
        assert self._kernel32 is not None and self._user32 is not None
        self._user32.AllowSetForegroundWindow(ctypes.c_uint(ASFW_ANY))

        # The primary creates its event immediately after the mutex.  Retry
        # briefly so rapid double-clicks cannot lose the activation request.
        for _ in range(40):
            handle = self._kernel32.OpenEventW(
                EVENT_MODIFY_STATE,
                False,
                self._activation_event_name,
            )
            if handle:
                try:
                    return bool(self._kernel32.SetEvent(handle))
                finally:
                    self._kernel32.CloseHandle(handle)
            if ctypes.get_last_error() != ERROR_FILE_NOT_FOUND:
                return False
            time.sleep(0.05)
        return False

    def start_activation_listener(self, handler: Callable[[], None]) -> None:
        if os.name != "nt" or not self._acquired or self._disposed or self._listener is not None:
            return
        if self._activation_event is None:
            return
        self._activation_handler = handler
        self._listener = threading.Thread(
            target=self._listen_for_activation,
            name="musicdl-activation-listener",
            daemon=True,
        )
        self._listener.start()

    def _listen_for_activation(self) -> None:
        assert self._kernel32 is not None and self._activation_event is not None
        event_handle = wintypes.HANDLE(self._activation_event)
        while not self._stop.is_set():
            result = self._kernel32.WaitForSingleObject(event_handle, 250)
            if result == WAIT_TIMEOUT:
                continue
            if result != WAIT_OBJECT_0:
                logging.warning("MusicDL activation wait failed with code %s", result)
                return
            handler = self._activation_handler
            if handler is None:
                continue
            try:
                handler()
            except Exception as exc:
                logging.warning("Unable to restore MusicDL from activation event: %s", exc)

    def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        self._stop.set()
        if self._listener is not None:
            self._listener.join(timeout=1.5)
            self._listener = None
        if os.name == "nt" and self._kernel32 is not None:
            if self._activation_event is not None:
                self._kernel32.CloseHandle(wintypes.HANDLE(self._activation_event))
            if self._mutex_handle is not None:
                self._kernel32.CloseHandle(wintypes.HANDLE(self._mutex_handle))
        self._activation_event = None
        self._mutex_handle = None
        self._activation_handler = None
        self._acquired = False


class WindowsTrayIcon:
    """Own one WinForms tray icon for this process only."""

    def __init__(
        self,
        icon_path: Path | None,
        on_show: Callable[[], None],
        on_exit: Callable[[], None],
    ) -> None:
        self._icon_path = icon_path
        self._on_show = on_show
        self._on_exit = on_exit
        self._notify_icon = None
        self._menu = None
        self._icon_image = None
        self._show_item = None
        self._exit_item = None
        self._show_handler = None
        self._exit_handler = None
        self._double_click_handler = None

    @property
    def is_visible(self) -> bool:
        return bool(self._notify_icon is not None and self._notify_icon.Visible)

    def ensure_visible(self) -> bool:
        """Create or re-show the icon. Must be called on the WinForms UI thread."""
        try:
            if self._notify_icon is None:
                self._create_on_ui()
            if self._notify_icon is not None:
                self._notify_icon.Visible = True
            return self.is_visible
        except Exception as exc:
            logging.warning("MusicDL tray icon initialization failed: %s", exc)
            return False

    def _create_on_ui(self) -> None:
        from System.Drawing import Icon
        from System.Windows.Forms import ContextMenuStrip, NotifyIcon, ToolStripMenuItem, ToolStripSeparator

        icon_image = None
        if self._icon_path is not None and self._icon_path.exists():
            try:
                icon_image = Icon(str(self._icon_path))
            except Exception:
                icon_image = None
        if icon_image is None:
            try:
                icon_image = Icon.ExtractAssociatedIcon(sys.executable)
            except Exception:
                icon_image = None

        tray = NotifyIcon()
        tray.Text = TRAY_TOOLTIP
        if icon_image is not None:
            tray.Icon = icon_image

        menu = ContextMenuStrip()
        menu.ShowImageMargin = False
        show_item = ToolStripMenuItem(TRAY_SHOW_TEXT)
        separator = ToolStripSeparator()
        exit_item = ToolStripMenuItem(TRAY_EXIT_TEXT)
        self._show_handler = lambda sender, args: self._on_show()
        self._exit_handler = lambda sender, args: self._on_exit()
        self._double_click_handler = lambda sender, args: self._on_show()
        show_item.Click += self._show_handler
        exit_item.Click += self._exit_handler
        menu.Items.Add(show_item)
        menu.Items.Add(separator)
        menu.Items.Add(exit_item)

        tray.DoubleClick += self._double_click_handler
        tray.ContextMenuStrip = menu
        tray.Visible = True

        self._notify_icon = tray
        self._menu = menu
        self._icon_image = icon_image
        self._show_item = show_item
        self._exit_item = exit_item

    def dispose(self) -> None:
        """Remove this process's tray icon. Prefer calling on the UI thread."""
        tray = self._notify_icon
        menu = self._menu
        icon_image = self._icon_image
        self._notify_icon = None
        self._menu = None
        self._icon_image = None
        self._show_item = None
        self._exit_item = None
        self._show_handler = None
        self._exit_handler = None
        self._double_click_handler = None

        if tray is not None:
            try:
                tray.Visible = False
                tray.ContextMenuStrip = None
                tray.Dispose()
            except Exception:
                pass
        if menu is not None:
            try:
                menu.Dispose()
            except Exception:
                pass
        if icon_image is not None:
            try:
                icon_image.Dispose()
            except Exception:
                pass
