"""Give this app's WebView2 audio session its own name and icon.

HTML audio inside WebView2 is decoded by an ``msedgewebview2.exe`` child
process. Windows therefore lists it in the volume mixer as "Microsoft Edge
WebView2". WebView2 has no setting to override that session identity, but the
Windows audio-session COM API can set its display name and icon directly.

The background poll below only touches sessions whose process is a descendant
of this app, so other WebView2 applications keep their own mixer entries.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import logging
import os
import sys
import threading
import uuid


LOGGER = logging.getLogger(__name__)
SCAN_INTERVAL_SECONDS = 0.25

_COINIT_MULTITHREADED = 0x0
_CLSCTX_ALL = 23
_E_RENDER = 0
_DEVICE_STATE_ACTIVE = 0x1
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TH32CS_SNAPPROCESS = 0x2
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

_CLSID_MM_DEVICE_ENUMERATOR = "bcde0395-e52f-467c-8e3d-c4579291692e"
_IID_IMM_DEVICE_ENUMERATOR = "a95664d2-9614-4f35-a746-de8db63617e6"
_IID_IAUDIO_SESSION_MANAGER2 = "77aa99a0-1bd6-484f-8bc7-2c654c9a9b6f"
_IID_IAUDIO_SESSION_CONTROL2 = "bfb7ff88-7239-4fc9-8fa2-07c950be9c6d"

# IAudioSessionControl vtable indexes.
_METHOD_GET_DISPLAY_NAME = 4
_METHOD_SET_DISPLAY_NAME = 5
_METHOD_GET_ICON_PATH = 6
_METHOD_SET_ICON_PATH = 7
# IAudioSessionControl2 extends IAudioSessionControl.
_METHOD_GET_PROCESS_ID = 14

_ole32 = None
_kernel32 = None


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def parse(cls, value: str) -> "_GUID":
        result = cls()
        ctypes.memmove(
            ctypes.byref(result),
            uuid.UUID(value).bytes_le,
            ctypes.sizeof(result),
        )
        return result


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


def _load_win32_apis() -> None:
    global _ole32, _kernel32
    if _ole32 is not None:
        return
    ole32 = ctypes.WinDLL("ole32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(_GUID),
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoCreateInstance.restype = ctypes.c_long
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.CoTaskMemFree.restype = None

    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_PROCESSENTRY32W),
    ]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_PROCESSENTRY32W),
    ]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
    ]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    _ole32 = ole32
    _kernel32 = kernel32


def _com_call(ptr, index: int, restype, argtypes, *args):
    vtable = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    function = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtable[index])
    return function(ptr, *args)


def _release(ptr) -> None:
    if ptr is not None and ptr.value:
        _com_call(ptr, 2, ctypes.c_ulong, ())
        ptr.value = None


def _query_interface(obj, iid: _GUID):
    result = ctypes.c_void_p()
    hr = _com_call(
        obj,
        0,
        ctypes.c_long,
        (ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)),
        ctypes.byref(iid),
        ctypes.byref(result),
    )
    if hr < 0 or not result.value:
        return None
    return result


def _get_session_string(control, method_index: int) -> str:
    raw = ctypes.c_void_p()
    hr = _com_call(
        control,
        method_index,
        ctypes.c_long,
        (ctypes.POINTER(ctypes.c_void_p),),
        ctypes.byref(raw),
    )
    if hr < 0 or not raw.value:
        return ""
    try:
        return ctypes.wstring_at(raw.value)
    finally:
        _ole32.CoTaskMemFree(raw)


def _set_session_string(control, method_index: int, value: str) -> int:
    return _com_call(
        control,
        method_index,
        ctypes.c_long,
        (wintypes.LPCWSTR, ctypes.c_void_p),
        value,
        None,
    )


def _create_device_enumerator():
    clsid = _GUID.parse(_CLSID_MM_DEVICE_ENUMERATOR)
    iid = _GUID.parse(_IID_IMM_DEVICE_ENUMERATOR)
    enumerator = ctypes.c_void_p()
    hr = _ole32.CoCreateInstance(
        ctypes.byref(clsid),
        None,
        _CLSCTX_ALL,
        ctypes.byref(iid),
        ctypes.byref(enumerator),
    )
    if hr < 0 or not enumerator.value:
        return None
    return enumerator


def _process_parents() -> dict[int, int]:
    parents: dict[int, int] = {}
    snapshot = _kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == _INVALID_HANDLE_VALUE:
        return parents
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        if not _kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            return parents
        while True:
            parents[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
            if not _kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                break
    finally:
        _kernel32.CloseHandle(snapshot)
    return parents


def _creation_time(pid: int) -> int | None:
    handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        created = _FILETIME()
        exited = _FILETIME()
        kernel = _FILETIME()
        user = _FILETIME()
        if not _kernel32.GetProcessTimes(
            handle,
            ctypes.byref(created),
            ctypes.byref(exited),
            ctypes.byref(kernel),
            ctypes.byref(user),
        ):
            return None
        return (int(created.dwHighDateTime) << 32) | int(created.dwLowDateTime)
    finally:
        _kernel32.CloseHandle(handle)


def _is_descendant(pid: int, root_pid: int, parents: dict[int, int], created_cache) -> bool:
    current = pid
    for _ in range(len(parents) + 1):
        if current == root_pid:
            return True
        parent = parents.get(current)
        if parent is None or parent == current:
            return False
        if parent not in created_cache:
            created_cache[parent] = _creation_time(parent)
        if current not in created_cache:
            created_cache[current] = _creation_time(current)
        parent_time = created_cache[parent]
        child_time = created_cache[current]
        if parent_time is None or child_time is None or parent_time > child_time:
            return False
        current = parent
    return False


def _scan_once(root_pid: int, display_name: str, icon_spec: str) -> None:
    enumerator = _create_device_enumerator()
    if enumerator is None:
        return
    devices = ctypes.c_void_p()
    try:
        hr = _com_call(
            enumerator,
            3,
            ctypes.c_long,
            (ctypes.c_int, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)),
            _E_RENDER,
            _DEVICE_STATE_ACTIVE,
            ctypes.byref(devices),
        )
        if hr < 0 or not devices.value:
            return

        device_count = ctypes.c_uint()
        hr = _com_call(
            devices,
            3,
            ctypes.c_long,
            (ctypes.POINTER(ctypes.c_uint),),
            ctypes.byref(device_count),
        )
        if hr < 0:
            return

        parents = None
        created_cache: dict[int, int | None] = {}
        manager_iid = _GUID.parse(_IID_IAUDIO_SESSION_MANAGER2)
        control2_iid = _GUID.parse(_IID_IAUDIO_SESSION_CONTROL2)

        for device_index in range(device_count.value):
            device = ctypes.c_void_p()
            hr = _com_call(
                devices,
                4,
                ctypes.c_long,
                (ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)),
                device_index,
                ctypes.byref(device),
            )
            if hr < 0 or not device.value:
                continue
            manager = ctypes.c_void_p()
            try:
                hr = _com_call(
                    device,
                    3,
                    ctypes.c_long,
                    (
                        ctypes.POINTER(_GUID),
                        wintypes.DWORD,
                        ctypes.c_void_p,
                        ctypes.POINTER(ctypes.c_void_p),
                    ),
                    ctypes.byref(manager_iid),
                    _CLSCTX_ALL,
                    None,
                    ctypes.byref(manager),
                )
                if hr < 0 or not manager.value:
                    continue
                sessions = ctypes.c_void_p()
                try:
                    hr = _com_call(
                        manager,
                        5,
                        ctypes.c_long,
                        (ctypes.POINTER(ctypes.c_void_p),),
                        ctypes.byref(sessions),
                    )
                    if hr < 0 or not sessions.value:
                        continue
                    session_count = ctypes.c_int()
                    hr = _com_call(
                        sessions,
                        3,
                        ctypes.c_long,
                        (ctypes.POINTER(ctypes.c_int),),
                        ctypes.byref(session_count),
                    )
                    if hr < 0:
                        continue

                    for session_index in range(session_count.value):
                        control = ctypes.c_void_p()
                        hr = _com_call(
                            sessions,
                            4,
                            ctypes.c_long,
                            (ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)),
                            session_index,
                            ctypes.byref(control),
                        )
                        if hr < 0 or not control.value:
                            continue
                        control2 = None
                        try:
                            current_name = _get_session_string(
                                control, _METHOD_GET_DISPLAY_NAME
                            )
                            current_icon = _get_session_string(
                                control, _METHOD_GET_ICON_PATH
                            )
                            if current_name == display_name and current_icon == icon_spec:
                                continue

                            control2 = _query_interface(control, control2_iid)
                            if control2 is None:
                                continue
                            pid_value = wintypes.DWORD()
                            hr = _com_call(
                                control2,
                                _METHOD_GET_PROCESS_ID,
                                ctypes.c_long,
                                (ctypes.POINTER(wintypes.DWORD),),
                                ctypes.byref(pid_value),
                            )
                            if hr < 0 or pid_value.value == 0:
                                continue

                            session_pid = int(pid_value.value)
                            if session_pid != root_pid:
                                if parents is None:
                                    parents = _process_parents()
                                if not _is_descendant(
                                    session_pid, root_pid, parents, created_cache
                                ):
                                    continue

                            if current_name != display_name:
                                _set_session_string(
                                    control, _METHOD_SET_DISPLAY_NAME, display_name
                                )
                            if current_icon != icon_spec:
                                _set_session_string(
                                    control, _METHOD_SET_ICON_PATH, icon_spec
                                )
                            LOGGER.info(
                                "Named WebView audio session pid=%s as %s with %s",
                                session_pid,
                                display_name,
                                icon_spec,
                            )
                        finally:
                            _release(control2)
                            _release(control)
                finally:
                    _release(sessions)
            finally:
                _release(manager)
                _release(device)
    finally:
        _release(devices)
        _release(enumerator)


def start_audio_session_branding(
    display_name: str,
    executable_path: str | None = None,
) -> threading.Event | None:
    """Start naming this process's WebView audio sessions for the mixer."""
    if os.name != "nt" or not display_name:
        return None
    _load_win32_apis()
    executable = executable_path or sys.executable
    icon_spec = f"{executable},0"
    stop_event = threading.Event()
    root_pid = os.getpid()

    def run() -> None:
        hr = _ole32.CoInitializeEx(None, _COINIT_MULTITHREADED)
        if hr not in (0, 1):
            LOGGER.warning("Audio session branding COM init failed: 0x%08X", hr & 0xFFFFFFFF)
            return
        try:
            while not stop_event.is_set():
                try:
                    _scan_once(root_pid, display_name, icon_spec)
                except Exception as exc:
                    LOGGER.debug("Audio session branding scan failed: %s", exc)
                if stop_event.wait(SCAN_INTERVAL_SECONDS):
                    break
        finally:
            _ole32.CoUninitialize()

    threading.Thread(
        target=run,
        name="musicdl-audio-session",
        daemon=True,
    ).start()
    return stop_event
