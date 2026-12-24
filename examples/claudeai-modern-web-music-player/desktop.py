"""Windows desktop launcher for the musicdl Soundtrack web player.

The web example uses Flask as a local backend.  This launcher runs that backend
on an ephemeral localhost port and presents its UI in a native WebView2 window,
so the packaged executable behaves like a desktop application.
"""
from __future__ import annotations

import ctypes
import json
import logging
import os
import shutil
import socket
import sys
import threading
import traceback
from pathlib import Path

from audio_session import start_audio_session_branding
from desktop_lifecycle import (
    ACTIVATION_EVENT_NAME,
    APP_USER_MODEL_ID,
    INSTANCE_MUTEX_NAME,
    SingleInstanceCoordinator,
    WindowsTrayIcon,
)


APP_NAME = "MusicDL Soundtrack"
WINDOW_TITLE = "Kitty的音乐站 - Kitty Music"
AUDIO_SESSION_NAME = "Kitty的音乐站"
WINDOW_SIZE = (1440, 900)
MIN_WINDOW_SIZE = (1080, 700)
PREFERRED_PORT = 52888
DOWNLOAD_FOLDER_NAME = "Musicdl"
PREVIOUS_SIDEBAR_DOWNLOAD_FOLDER = "下载音乐"


def _base_dir() -> Path:
    """Return the source directory or PyInstaller's temporary bundle root."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)
    return Path(__file__).resolve().parent


def _app_data_dir() -> Path:
    root = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    path = root / "MusicDL" / "Soundtrack"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _runtime_icon_path() -> Path:
    """Use the embedded listening-cat icon when frozen and its source asset in dev mode."""
    if getattr(sys, "frozen", False):
        return _base_dir() / "assets" / "listening-cat.ico"
    return Path(__file__).resolve().parent / "assets" / "listening-cat.ico"


def _set_app_user_model_id() -> None:
    """Give the desktop window its own stable Windows taskbar identity."""
    if os.name != "nt":
        return
    try:
        result = ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            ctypes.c_wchar_p(APP_USER_MODEL_ID)
        )
        if result != 0:
            raise OSError(f"HRESULT 0x{result & 0xFFFFFFFF:08X}")
    except Exception as exc:
        logging.warning("Unable to set Windows AppUserModelID: %s", exc)


def _port_has_listener(port: int) -> bool:
    """Return True when another local server already owns the TCP port."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.settimeout(0.15)
            return probe.connect_ex(("127.0.0.1", port)) == 0
    except OSError:
        return False


def _runtime_app_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def _default_download_dir() -> Path:
    from platformdirs import user_music_dir

    return Path(user_music_dir()) / DOWNLOAD_FOLDER_NAME


def _configured_download_dir(data_dir: Path, default_dir: Path) -> Path:
    settings_path = data_dir / "settings.json"
    try:
        with settings_path.open("r", encoding="utf-8") as fp:
            raw = str(json.load(fp).get("download_dir") or "").strip()
        if raw:
            expanded = os.path.expandvars(os.path.expanduser(raw.strip('"')))
            candidate = Path(expanded)
            if candidate.is_absolute():
                return candidate
    except (OSError, ValueError, TypeError):
        pass
    return default_dir


def _migrate_legacy_downloads(legacy_dir: Path, target_dir: Path) -> None:
    """Move older download files and their lyric/cover sidecars once."""
    if not legacy_dir.is_dir() or legacy_dir.resolve() == target_dir.resolve():
        return
    target_dir.mkdir(parents=True, exist_ok=True)
    for source in sorted(legacy_dir.rglob("*")):
        if not source.is_file() or source.name.endswith((".part", ".tmp")):
            continue
        destination = target_dir / source.name
        if destination.exists():
            folder_suffix = source.parent.name if source.parent != legacy_dir else "旧下载"
            destination = target_dir / f"{source.stem} ({folder_suffix}){source.suffix}"
            counter = 2
            while destination.exists():
                destination = target_dir / f"{source.stem} ({folder_suffix} {counter}){source.suffix}"
                counter += 1
        try:
            shutil.move(str(source), str(destination))
            logging.info("Migrated downloaded music: %s -> %s", source, destination)
        except Exception as exc:
            logging.warning("Unable to migrate downloaded music %s: %s", source, exc)


def _configure_runtime() -> tuple[Path, Path, Path]:
    """Set persistent paths and make stdout/stderr safe in windowed mode."""
    from platformdirs import user_downloads_dir

    data_dir = _app_data_dir()
    storage_dir = data_dir / "WebView2"
    storage_dir.mkdir(parents=True, exist_ok=True)

    default_download_dir = _default_download_dir()
    download_dir = _configured_download_dir(data_dir, default_download_dir)
    try:
        download_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        download_dir = default_download_dir
        download_dir.mkdir(parents=True, exist_ok=True)
    os.environ["MUSICDL_DEFAULT_DOWNLOAD_DIR"] = str(default_download_dir)
    os.environ["MUSICDL_DOWNLOAD_DIR"] = str(download_dir)
    os.environ["MUSICDL_SETTINGS_FILE"] = str(data_dir / "settings.json")

    log_path = data_dir / "soundtrack.log"
    if sys.stdout is None or sys.stderr is None:
        log_stream = log_path.open("a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = log_stream
        if sys.stderr is None:
            sys.stderr = log_stream
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.FileHandler(log_path, encoding="utf-8")],
    )
    for legacy_dir in (
        Path(user_downloads_dir()) / "MusicDL",
        _runtime_app_root() / PREVIOUS_SIDEBAR_DOWNLOAD_FOLDER,
    ):
        _migrate_legacy_downloads(legacy_dir, download_dir)
    return data_dir, storage_dir, download_dir


def _show_error(message: str) -> None:
    if os.name == "nt":
        try:
            ctypes.windll.user32.MessageBoxW(None, message, APP_NAME, 0x10)
            return
        except Exception:
            pass
    print(message, file=sys.stderr)


class DesktopWindowBridge:
    """JavaScript bridge used by the custom dark window controls."""

    CLOSE_BEHAVIORS = {"ask", "hide_to_tray", "exit"}

    def __init__(self, icon_path: Path | None = None, settings_file: Path | None = None) -> None:
        self._window = None
        self._maximized = False
        self._drag_origin: tuple[int, int] | None = None
        self._settings_file = settings_file
        self._force_closing = False
        self._hidden_to_tray = False
        self._close_behavior = self._load_close_behavior()
        self._tray = WindowsTrayIcon(
            icon_path=icon_path,
            on_show=self._show_window_on_ui,
            on_exit=self._force_close_on_ui,
        )

    def _load_close_behavior(self) -> str:
        if self._settings_file is None:
            return "ask"
        try:
            with self._settings_file.open("r", encoding="utf-8") as fp:
                value = str(json.load(fp).get("close_behavior") or "ask").strip().lower()
            return value if value in self.CLOSE_BEHAVIORS else "ask"
        except (OSError, ValueError, TypeError):
            return "ask"

    def bind(self, window) -> None:
        self._window = window
        window.events.maximized += self._on_maximized
        window.events.restored += self._on_restored
        window.events.loaded += self._disable_autofill
        window.events.loaded += self._ensure_tray_icon
        window.events.closing += self._on_closing
        window.events.closed += self._on_closed

    def _apply_autofill_settings(self) -> None:
        try:
            native = getattr(self._window, "native", None)
            webview_control = getattr(native, "webview", None)
            core = getattr(webview_control, "CoreWebView2", None)
            if core is None:
                return
            core.Settings.IsGeneralAutofillEnabled = False
            core.Settings.IsPasswordAutosaveEnabled = False
        except Exception as exc:
            logging.warning("Unable to disable WebView autofill: %s", exc)

    def _disable_autofill(self) -> None:
        """Keep the WebView from offering previously typed form values."""
        try:
            native = getattr(self._window, "native", None)
            if native is None:
                return
            from System import Action

            native.Invoke(Action(self._apply_autofill_settings))
        except Exception as exc:
            logging.warning("Unable to schedule WebView autofill settings: %s", exc)

    def _on_maximized(self) -> None:
        self._maximized = True

    def _on_restored(self) -> None:
        self._maximized = False

    def _ensure_tray_icon(self) -> None:
        try:
            native = getattr(self._window, "native", None)
            if native is None:
                return
            from System import Action

            native.Invoke(Action(self._ensure_tray_on_ui))
        except Exception as exc:
            logging.warning("Unable to create tray icon: %s", exc)

    def _ensure_tray_on_ui(self) -> None:
        if not self._tray.ensure_visible():
            logging.warning("MusicDL tray icon is not visible after initialization")

    def _dispose_tray_icon_on_ui(self) -> None:
        self._tray.dispose()

    def _on_closed(self) -> None:
        self._hidden_to_tray = False
        self._dispose_tray_icon_on_ui()

    def _show_window_on_ui(self) -> None:
        if self._window is None:
            return
        try:
            native = getattr(self._window, "native", None)
            if native is None:
                return
            from System.Windows.Forms import FormWindowState

            native.ShowInTaskbar = True
            if native.WindowState == FormWindowState.Minimized:
                native.WindowState = FormWindowState.Normal
            native.Show()
            native.Activate()
            try:
                hwnd = int(native.Handle.ToInt64())
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                user32.SetForegroundWindow(hwnd)
            except Exception:
                pass
            self._hidden_to_tray = False
            logging.info("MusicDL window restored from tray")
        except Exception as exc:
            logging.warning("Unable to restore window from tray: %s", exc)

    def _hide_window_on_ui(self) -> bool:
        if self._window is None:
            return False
        if not self._tray.ensure_visible():
            return False
        try:
            native = getattr(self._window, "native", None)
            if native is None:
                return False
            native.ShowInTaskbar = False
            native.Hide()
            self._hidden_to_tray = True
            logging.info("MusicDL window hidden to tray; background process kept alive")
            return True
        except Exception as exc:
            logging.warning("Unable to hide window to tray: %s", exc)
            return False

    def _request_close_prompt(self) -> bool:
        try:
            native = getattr(self._window, "native", None)
            control = getattr(native, "webview", None)
            core = getattr(control, "CoreWebView2", None)
            if core is None:
                return False
            core.ExecuteScriptAsync("window.showClosePrompt && window.showClosePrompt();")
            return True
        except Exception as exc:
            logging.warning("Unable to show close prompt: %s", exc)
            return False

    def _force_close_on_ui(self) -> None:
        self._force_closing = True
        self._dispose_tray_icon_on_ui()
        try:
            native = getattr(self._window, "native", None)
            if native is not None:
                native.Close()
        except Exception:
            if self._window is not None:
                self._window.destroy()

    def _on_closing(self):
        if self._force_closing:
            return None
        behavior = self._close_behavior if self._close_behavior in self.CLOSE_BEHAVIORS else "ask"
        if behavior == "exit":
            self._force_closing = True
            self._dispose_tray_icon_on_ui()
            return None
        if behavior == "hide_to_tray":
            return False if self._hide_window_on_ui() else None
        if self._request_close_prompt():
            return False
        return None

    def minimize_window(self) -> None:
        if self._window is not None:
            self._window.minimize()

    def begin_window_drag(self) -> bool:
        """Enter Windows' native caption drag loop for the frameless window.

        This is intentionally one blocking bridge call for the whole gesture.
        The previous implementation sent one JS -> Python IPC call per animation
        frame, which becomes visibly laggy as soon as the search lists grow.
        """
        if self._window is None:
            return False
        try:
            native = getattr(self._window, "native", None)
            if native is None:
                return False
            from System import Action

            logging.info("Native window drag started")
            native.Invoke(Action(self._native_window_drag_on_ui))
            logging.info("Native window drag ended")
            return True
        except Exception as exc:
            logging.warning("Unable to start native window drag: %s", exc)
            return False

    def _native_window_drag_on_ui(self) -> None:
        if self._window is None:
            return
        try:
            hwnd = int(self._window.native.Handle.ToInt64())
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.ReleaseCapture()
            # WM_NCLBUTTONDOWN + HTCAPTION lets Windows own the move loop until
            # the mouse button is released; no per-frame browser IPC is needed.
            user32.SendMessageW(hwnd, 0x00A1, 0x0002, 0)
        except Exception as exc:
            logging.warning("Native window move loop failed: %s", exc)

    def move_window_drag(self, dx: float, dy: float) -> None:
        if self._window is None or self._drag_origin is None:
            return
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        try:
            hwnd = int(self._window.native.Handle.ToInt64())
        except Exception:
            return
        x = self._drag_origin[0] + int(round(dx))
        y = self._drag_origin[1] + int(round(dy))
        user32.SetWindowPos(hwnd, 0, x, y, 0, 0, 0x0001 | 0x0004 | 0x0010)

    def end_window_drag(self) -> None:
        self._drag_origin = None

    def toggle_maximize_window(self) -> None:
        if self._window is None:
            return
        if self._maximized:
            self._window.restore()
        else:
            self._window.maximize()

    def close_window(self) -> None:
        if self._window is not None:
            try:
                native = getattr(self._window, "native", None)
                if native is None:
                    self._window.destroy()
                    return
                from System import Action

                native.Invoke(Action(self._force_close_on_ui))
            except Exception:
                self._force_closing = True
                self._window.destroy()

    def hide_window(self) -> bool:
        if self._window is None:
            return False
        try:
            native = getattr(self._window, "native", None)
            if native is None:
                return False
            from System import Action

            result = {"ok": False}
            native.Invoke(Action(lambda: result.__setitem__("ok", self._hide_window_on_ui())))
            return bool(result["ok"])
        except Exception as exc:
            logging.warning("Unable to hide window through bridge: %s", exc)
            return False

    def show_window(self) -> bool:
        if self._window is None:
            return False
        try:
            native = getattr(self._window, "native", None)
            if native is None:
                return False
            from System import Action

            native.Invoke(Action(self._show_window_on_ui))
            return True
        except Exception as exc:
            logging.warning("Unable to show window through bridge: %s", exc)
            return False

    def choose_download_directory(self, current_dir: str = "") -> str:
        """Open the native Windows folder picker for the download location."""
        if self._window is None:
            return ""
        try:
            native = getattr(self._window, "native", None)
            if native is None:
                return ""
            from System import Action

            result = {"path": ""}

            def choose_on_ui() -> None:
                try:
                    from System.Windows.Forms import DialogResult, FolderBrowserDialog

                    dialog = FolderBrowserDialog()
                    dialog.Description = "选择 Musicdl 下载目录"
                    dialog.ShowNewFolderButton = True
                    initial = str(current_dir or os.environ.get("MUSICDL_DOWNLOAD_DIR") or "").strip()
                    if initial and os.path.isdir(initial):
                        dialog.SelectedPath = initial
                    if dialog.ShowDialog(native) == DialogResult.OK:
                        result["path"] = str(dialog.SelectedPath or "")
                except Exception as exc:
                    logging.warning("Download directory picker failed: %s", exc)

            native.Invoke(Action(choose_on_ui))
            return str(result["path"] or "")
        except Exception as exc:
            logging.warning("Unable to open download directory picker: %s", exc)
            return ""

    def activate_from_external(self) -> bool:
        """Thread-safe callback used when a second MusicDL instance launches."""
        logging.info("MusicDL activation requested by a second instance")
        return self.show_window()

    def set_close_behavior(self, value) -> str:
        behavior = str(value or "ask").strip().lower()
        self._close_behavior = behavior if behavior in self.CLOSE_BEHAVIORS else "ask"
        return self._close_behavior


def main() -> int:
    single_instance = SingleInstanceCoordinator(
        mutex_name=INSTANCE_MUTEX_NAME,
        activation_event_name=ACTIVATION_EVENT_NAME,
    )
    if not single_instance.acquire():
        single_instance.signal_existing()
        return 0

    _set_app_user_model_id()
    data_dir, storage_dir, download_dir = _configure_runtime()
    server = None
    audio_brand_stop = None
    try:
        # Import after environment setup because the backend creates its
        # download directory at import time.
        import app as backend
        from werkzeug.serving import make_server
        import webview

        for candidate_port in range(PREFERRED_PORT, PREFERRED_PORT + 10):
            if _port_has_listener(candidate_port):
                continue
            try:
                server = make_server("127.0.0.1", candidate_port, backend.app, threaded=True)
                break
            except OSError:
                continue
        if server is None:
            server = make_server("127.0.0.1", 0, backend.app, threaded=True)
        port = int(server.server_port)
        server_thread = threading.Thread(
            target=server.serve_forever,
            name="musicdl-flask",
            daemon=True,
        )
        server_thread.start()
        logging.info(
            "Backend started at http://127.0.0.1:%s; downloads=%s",
            port,
            download_dir,
        )

        # The page's "保存到本地" button triggers a browser download.
        webview.settings["ALLOW_DOWNLOADS"] = True
        webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True
        # Disable pywebview's mousemove bridge; the JS bridge below enters the
        # native Windows move loop instead, avoiding per-frame IPC stalls.
        webview.settings["DRAG_REGION_SELECTOR"] = ".pywebview-drag-region-disabled"
        webview.settings["DRAG_REGION_DIRECT_TARGET_ONLY"] = True
        icon_path = _runtime_icon_path()
        window_bridge = DesktopWindowBridge(
            icon_path=icon_path,
            settings_file=data_dir / "settings.json",
        )

        window = webview.create_window(
            WINDOW_TITLE,
            url=f"http://127.0.0.1:{port}/",
            width=WINDOW_SIZE[0],
            height=WINDOW_SIZE[1],
            min_size=MIN_WINDOW_SIZE,
            resizable=True,
            frameless=True,
            easy_drag=False,
            shadow=True,
            background_color="#0b0b0f",
            text_select=True,
            zoomable=True,
            js_api=window_bridge,
        )
        window_bridge.bind(window)
        window.events.loaded += lambda: single_instance.start_activation_listener(
            window_bridge.activate_from_external
        )
        audio_session_icon = str(icon_path) if icon_path.exists() else sys.executable
        audio_brand_stop = start_audio_session_branding(
            AUDIO_SESSION_NAME,
            audio_session_icon,
        )
        webview.start(
            gui="edgechromium",
            debug=False,
            private_mode=False,
            storage_path=str(storage_dir),
            icon=str(icon_path) if icon_path.exists() else None,
        )
        return 0
    except Exception as exc:
        details = f"{APP_NAME} 启动失败：\n\n{exc}"
        logging.error("%s\n%s", details, traceback.format_exc())
        _show_error(
            details
            + "\n\n请确认已安装 Microsoft Edge WebView2 Runtime。\n"
            + f"详细日志：{data_dir / 'soundtrack.log'}"
        )
        return 1
    finally:
        single_instance.dispose()
        if audio_brand_stop is not None:
            audio_brand_stop.set()
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
