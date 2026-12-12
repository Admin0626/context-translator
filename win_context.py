"""Windows foreground context, UI Automation, clipboard, and monitor geometry."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import ctypes as ct
from ctypes import wintypes as wt
from dataclasses import dataclass
import os
from threading import Condition
import time
from uuid import UUID

from config import MANUAL_COPY_APPS, process_key


user32 = ct.WinDLL("user32", use_last_error=True)
kernel32 = ct.WinDLL("kernel32", use_last_error=True)
advapi32 = ct.WinDLL("advapi32", use_last_error=True)
ole32 = ct.WinDLL("ole32", use_last_error=True)
oleaut32 = ct.WinDLL("oleaut32", use_last_error=True)

PHWND = ct.POINTER(wt.HWND)
PDWORD = ct.POINTER(wt.DWORD)
PVOID = ct.c_void_p
PPVOID = ct.POINTER(PVOID)
ULONG_PTR = ct.c_size_t
HRESULT = ct.c_long
MAX_TEXT = 30_000


def _api(dll, name, result, *args):
    function = getattr(dll, name)
    function.restype = result
    function.argtypes = args
    return function


get_foreground = _api(user32, "GetForegroundWindow", wt.HWND)
_window_pid = _api(user32, "GetWindowThreadProcessId", wt.DWORD, wt.HWND, PDWORD)
_window_text = _api(user32, "GetWindowTextW", ct.c_int, wt.HWND, wt.LPWSTR, ct.c_int)
_open_process = _api(kernel32, "OpenProcess", wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
_process_name = _api(kernel32, "QueryFullProcessImageNameW", wt.BOOL,
                     wt.HANDLE, wt.DWORD, wt.LPWSTR, PDWORD)
_close_handle = _api(kernel32, "CloseHandle", wt.BOOL, wt.HANDLE)
_create_mutex = _api(kernel32, "CreateMutexW", wt.HANDLE, PVOID, wt.BOOL, wt.LPCWSTR)
_open_token = _api(advapi32, "OpenProcessToken", wt.BOOL, wt.HANDLE, wt.DWORD, PHWND)
_token_info = _api(advapi32, "GetTokenInformation", wt.BOOL, wt.HANDLE, ct.c_int,
                   PVOID, wt.DWORD, PDWORD)
_async_key = _api(user32, "GetAsyncKeyState", ct.c_short, ct.c_int)
_cursor = _api(user32, "GetPhysicalCursorPos", wt.BOOL, ct.POINTER(wt.POINT))
double_click_time = _api(user32, "GetDoubleClickTime", wt.UINT)
system_metric = _api(user32, "GetSystemMetrics", ct.c_int, ct.c_int)
_window_rect = _api(user32, "GetWindowRect", wt.BOOL, wt.HWND, ct.POINTER(wt.RECT))
_set_thread_dpi = _api(user32, "SetThreadDpiAwarenessContext", PVOID, PVOID)
_class_name = _api(user32, "GetClassNameW", ct.c_int, wt.HWND, wt.LPWSTR, ct.c_int)


@contextmanager
def single_instance(name: str = r"Local\ContextTranslator.Singleton"):
    ct.set_last_error(0)
    handle = _create_mutex(None, False, name)
    error = ct.get_last_error()
    if not handle:
        raise ct.WinError(error)
    try:
        yield error != 183  # ERROR_ALREADY_EXISTS
    finally:
        _close_handle(handle)


@dataclass(frozen=True)
class SourceWindow:
    hwnd: int
    pid: int
    process: str
    title: str

    def still_foreground(self) -> bool:
        return bool(self.hwnd and get_foreground() == self.hwnd and _pid(self.hwnd) == self.pid)


def _pid(hwnd: int | None) -> int:
    pid = wt.DWORD()
    if hwnd:
        _window_pid(hwnd, ct.byref(pid))
    return pid.value


def foreground_window(hwnd: int | None = None) -> SourceWindow | None:
    hwnd = hwnd or get_foreground()
    pid = _pid(hwnd)
    if not pid or pid == os.getpid():
        return None
    title = ct.create_unicode_buffer(1024)
    _window_text(hwnd, title, len(title))
    process = ""
    handle = _open_process(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if handle:
        try:
            path = ct.create_unicode_buffer(32768)
            length = wt.DWORD(len(path))
            if _process_name(handle, 0, path, ct.byref(length)):
                process = process_key(path.value)
        finally:
            _close_handle(handle)
    return SourceWindow(hwnd, pid, process, title.value)


def _elevated(pid: int) -> bool | None:
    process = _open_process(0x1000, False, pid)
    if not process:
        return None
    try:
        token = wt.HANDLE()
        if not _open_token(process, 0x0008, ct.byref(token)):  # TOKEN_QUERY
            return None
        try:
            value, length = wt.DWORD(), wt.DWORD()
            if _token_info(token, 20, ct.byref(value), ct.sizeof(value), ct.byref(length)):
                return bool(value.value)  # TokenElevation
            return None
        finally:
            _close_handle(token)
    finally:
        _close_handle(process)


def key_down(key: int) -> bool:
    return bool(_async_key(key) & 0x8000)


def modifiers_down() -> bool:
    return any(key_down(key) for key in (0x10, 0x11, 0x12, 0x5B, 0x5C))


def cursor_position() -> tuple[int, int]:
    point = wt.POINT()
    if not _cursor(ct.byref(point)):
        raise ct.WinError(ct.get_last_error())
    return point.x, point.y


class _MonitorInfo(ct.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT), ("rcWork", wt.RECT),
                ("dwFlags", wt.DWORD), ("szDevice", wt.WCHAR * 32)]


_MonitorCallback = ct.WINFUNCTYPE(wt.BOOL, wt.HMONITOR, wt.HDC, ct.POINTER(wt.RECT), wt.LPARAM)
_enum_monitors = _api(user32, "EnumDisplayMonitors", wt.BOOL, wt.HDC, ct.POINTER(wt.RECT),
                      _MonitorCallback, wt.LPARAM)
_monitor_info = _api(user32, "GetMonitorInfoW", wt.BOOL, wt.HMONITOR, ct.POINTER(_MonitorInfo))


@dataclass(frozen=True)
class PixelRect:
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top

    def intersection(self, other: PixelRect) -> PixelRect | None:
        rect = PixelRect(max(self.left, other.left), max(self.top, other.top),
                         min(self.right, other.right), min(self.bottom, other.bottom))
        return rect if rect.width > 0 and rect.height > 0 else None

    @classmethod
    def between(cls, start: tuple[int, int], end: tuple[int, int]) -> PixelRect:
        left, right = sorted((start[0], end[0]))
        top, bottom = sorted((start[1], end[1]))
        return cls(left, top, right + 1, bottom + 1)


def physical_monitors() -> dict[str, PixelRect]:
    monitors = {}

    @_MonitorCallback
    def add(handle, _dc, _rect, _data):
        info = _MonitorInfo(cbSize=ct.sizeof(_MonitorInfo))
        if not _monitor_info(handle, ct.byref(info)):
            return False
        rect = info.rcMonitor
        monitors[info.szDevice.casefold()] = PixelRect(rect.left, rect.top, rect.right, rect.bottom)
        return True

    previous_dpi = _set_thread_dpi(PVOID(-4))  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
    try:
        if not _enum_monitors(None, None, add, 0):
            raise ct.WinError(ct.get_last_error())
    finally:
        if previous_dpi:
            _set_thread_dpi(previous_dpi)
    return monitors


def window_rect(hwnd: int) -> PixelRect | None:
    rect = wt.RECT()
    if _window_rect(hwnd, ct.byref(rect)):
        return PixelRect(rect.left, rect.top, rect.right, rect.bottom)
    return None


def is_taskbar(hwnd: int) -> bool:
    name = ct.create_unicode_buffer(128)
    _class_name(hwnd, name, len(name))
    return name.value in {"Shell_TrayWnd", "Shell_SecondaryTrayWnd", "NotifyIconOverflowWindow"}


# COM slot numbers are from the Windows SDK UIAutomationClient.h interface declarations.
class _Guid(ct.Structure):
    _fields_ = [("bytes", ct.c_ubyte * 16)]

    @classmethod
    def parse(cls, value: str):
        return cls.from_buffer_copy(UUID(value).bytes_le)


_CUIA8 = _Guid.parse("e22ad333-b25f-460c-83d0-0581107395c9")
_CUIA = _Guid.parse("ff48dba4-60ef-4201-aa87-54103eef594e")
_IUIA = _Guid.parse("30cbe57d-d9d0-452a-ab13-7ac5ac4825ee")
_IUIA2 = _Guid.parse("34723aff-0c9d-49d0-9896-7ab52df8cd8a")
_ITEXT = _Guid.parse("32eba289-3583-42c9-9c59-3b6d9a1e9b6a")
_co_init = _api(ole32, "CoInitializeEx", HRESULT, PVOID, wt.DWORD)
_co_exit = _api(ole32, "CoUninitialize", None)
_co_create = _api(ole32, "CoCreateInstance", HRESULT, ct.POINTER(_Guid), PVOID,
                  wt.DWORD, ct.POINTER(_Guid), PPVOID)
_bstr_free = _api(oleaut32, "SysFreeString", None, PVOID)
_bstr_length = _api(oleaut32, "SysStringLen", wt.UINT, PVOID)


def _method(obj: PVOID, slot: int, result, *types):
    vtable = ct.cast(obj, ct.POINTER(ct.POINTER(PVOID))).contents
    return ct.WINFUNCTYPE(result, PVOID, *types)(vtable[slot])


class _UiaError(Exception):
    pass


def _call(obj: PVOID, slot: int, types: tuple, *args) -> None:
    if _method(obj, slot, HRESULT, *types)(obj, *args) < 0:
        raise _UiaError


def _release(obj: PVOID) -> None:
    _method(obj, 2, wt.ULONG)(obj)


@dataclass(frozen=True)
class Selection:
    text: str = ""
    reason: str = ""
    unavailable: bool = False


def uia_selection(source: SourceWindow) -> Selection:
    """Read TextPattern in an MTA worker and flag when copying is a valid fallback."""
    if _co_init(None, 0) < 0:  # COINIT_MULTITHREADED
        return Selection(unavailable=True)
    try:
        with ExitStack() as release:
            automation, automation2 = PVOID(), PVOID()
            if _co_create(ct.byref(_CUIA8), None, 1, ct.byref(_IUIA), ct.byref(automation)) < 0:
                if _co_create(ct.byref(_CUIA), None, 1, ct.byref(_IUIA), ct.byref(automation)) < 0:
                    return Selection(unavailable=True)
            release.callback(_release, automation)
            query_interface = _method(automation, 0, HRESULT, ct.POINTER(_Guid), PPVOID)
            if query_interface(automation, ct.byref(_IUIA2), ct.byref(automation2)) >= 0 and automation2:
                release.callback(_release, automation2)
                _method(automation2, 61, HRESULT, wt.DWORD)(automation2, 450)  # ConnectionTimeout
                _method(automation2, 63, HRESULT, wt.DWORD)(automation2, 650)  # TransactionTimeout
            focused = PVOID()
            _call(automation, 8, (PPVOID,), ct.byref(focused))  # GetFocusedElement
            if not focused:
                return Selection(unavailable=True)
            release.callback(_release, focused)
            if not source.still_foreground():
                return Selection(reason="取词期间焦点发生变化。")
            password = wt.BOOL()
            _call(focused, 35, (ct.POINTER(wt.BOOL),), ct.byref(password))  # CurrentIsPassword
            if password.value:
                return Selection(reason="当前控件是密码输入框。")
            pid = ct.c_int()
            _call(focused, 20, (ct.POINTER(ct.c_int),), ct.byref(pid))  # CurrentProcessId
            if pid.value != source.pid:
                return Selection(unavailable=True)
            pattern = PVOID()
            get_pattern = _method(focused, 14, HRESULT, ct.c_int, ct.POINTER(_Guid), PPVOID)
            result = get_pattern(focused, 10014, ct.byref(_ITEXT), ct.byref(pattern))  # UIA_TextPatternId
            if (result & 0xFFFFFFFF) in (0x80004002, 0x80040204) or (result >= 0 and not pattern):
                return Selection(unavailable=True)
            if result < 0:
                raise _UiaError
            release.callback(_release, pattern)
            ranges = PVOID()
            _call(pattern, 5, (PPVOID,), ct.byref(ranges))  # GetSelection
            if not ranges:
                return Selection(unavailable=True)
            release.callback(_release, ranges)
            count = ct.c_int()
            _call(ranges, 3, (ct.POINTER(ct.c_int),), ct.byref(count))  # Length
            parts = []
            remaining = MAX_TEXT + 1
            for index in range(count.value):
                text_range, bstr = PVOID(), PVOID()
                _call(ranges, 4, (ct.c_int, PPVOID), index, ct.byref(text_range))  # GetElement
                if not text_range:
                    continue
                try:
                    _call(text_range, 12, (ct.c_int, PPVOID), remaining, ct.byref(bstr))  # GetText
                    part = ct.wstring_at(bstr, _bstr_length(bstr)) if bstr else ""
                    if part:
                        parts.append(part)
                        remaining -= len(part) + bool(len(parts) > 1)
                    if remaining <= 0:
                        return Selection(reason="选区太长，请缩小选区。")
                finally:
                    if bstr:
                        _bstr_free(bstr)
                    _release(text_range)
            text = "\n".join(parts).strip()
            return Selection(text=text, unavailable=not text)
    except _UiaError:
        return Selection(unavailable=True)
    finally:
        _co_exit()


_add_clip_listener = _api(user32, "AddClipboardFormatListener", wt.BOOL, wt.HWND)
_remove_clip_listener = _api(user32, "RemoveClipboardFormatListener", wt.BOOL, wt.HWND)
_open_clipboard = _api(user32, "OpenClipboard", wt.BOOL, wt.HWND)
_close_clipboard = _api(user32, "CloseClipboard", wt.BOOL)
_empty_clipboard = _api(user32, "EmptyClipboard", wt.BOOL)
_clip_sequence = _api(user32, "GetClipboardSequenceNumber", wt.DWORD)
_enum_formats = _api(user32, "EnumClipboardFormats", wt.UINT, wt.UINT)
_get_clip = _api(user32, "GetClipboardData", wt.HANDLE, wt.UINT)
_set_clip = _api(user32, "SetClipboardData", wt.HANDLE, wt.UINT, wt.HANDLE)
_global_alloc = _api(kernel32, "GlobalAlloc", wt.HGLOBAL, wt.UINT, ct.c_size_t)
_global_free = _api(kernel32, "GlobalFree", wt.HGLOBAL, wt.HGLOBAL)
_global_lock = _api(kernel32, "GlobalLock", PVOID, wt.HGLOBAL)
_global_unlock = _api(kernel32, "GlobalUnlock", wt.BOOL, wt.HGLOBAL)
_global_size = _api(kernel32, "GlobalSize", ct.c_size_t, wt.HGLOBAL)
CF_UNICODETEXT = 13
_SAFE_FORMATS = {1, 7, CF_UNICODETEXT, 16}  # CF_TEXT, CF_OEMTEXT, CF_UNICODETEXT, CF_LOCALE
_MAX_CLIP_BYTES = 8 * 1024 * 1024


class _KeyboardInput(ct.Structure):
    _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ULONG_PTR)]


class _MouseInput(ct.Structure):
    _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD), ("dwFlags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ULONG_PTR)]


class _InputUnion(ct.Union):
    _fields_ = [("mi", _MouseInput), ("ki", _KeyboardInput)]


class _Input(ct.Structure):
    _fields_ = [("type", wt.DWORD), ("data", _InputUnion)]


_send_input = _api(user32, "SendInput", wt.UINT, wt.UINT, ct.POINTER(_Input), ct.c_int)


def _copy_keys() -> bool:
    keys = (_Input * 4)(
        *(_Input(1, _InputUnion(ki=_KeyboardInput(key, 0, flags, 0, 0)))
          for key, flags in ((0x11, 0), (0x43, 0), (0x43, 2), (0x11, 2)))
    )
    count = _send_input(len(keys), keys, ct.sizeof(_Input))
    if 0 < count < len(keys):
        offset = 2 if count == 2 else 3
        pending_keyups = ct.cast(ct.byref(keys, ct.sizeof(_Input) * offset), ct.POINTER(_Input))
        _send_input(len(keys) - offset, pending_keyups, ct.sizeof(_Input))
    return count == len(keys)


@contextmanager
def _opened_clipboard(hwnd: int, deadline: float):
    while not _open_clipboard(hwnd):
        if time.monotonic() >= deadline:
            raise TimeoutError
        time.sleep(0.01)
    try:
        yield
    finally:
        _close_clipboard()


def _formats() -> list[int]:
    found = []
    current = 0
    while True:
        ct.set_last_error(0)
        current = _enum_formats(current)
        if not current:
            if error := ct.get_last_error():
                raise ct.WinError(error)
            return found
        found.append(current)


def _clipboard_bytes(format_id: int) -> bytes:
    handle = _get_clip(format_id)
    size = _global_size(handle) if handle else 0
    if not 0 < size <= _MAX_CLIP_BYTES:
        raise ValueError("剪贴板格式大小超出可处理范围。")
    pointer = _global_lock(handle)
    if not pointer:
        raise ct.WinError(ct.get_last_error())
    try:
        return ct.string_at(pointer, size)
    finally:
        _global_unlock(handle)


@contextmanager
def _prepared_restore(data: dict[int, bytes]):
    # Allocate and fill every handle before emptying the existing clipboard.
    handles = {}
    try:
        for format_id, value in data.items():
            handle = _global_alloc(0x0002, len(value))  # GMEM_MOVEABLE
            if not handle:
                raise ct.WinError(ct.get_last_error())
            handles[format_id] = handle
            pointer = _global_lock(handle)
            if not pointer:
                raise ct.WinError(ct.get_last_error())
            ct.memmove(pointer, value, len(value))
            _global_unlock(handle)
        yield handles
    finally:
        for handle in handles.values():
            _global_free(handle)


def _unicode_text(formats: list[int]) -> str:
    if not {1, 7, CF_UNICODETEXT}.intersection(formats):
        return ""
    value = _clipboard_bytes(CF_UNICODETEXT)
    end = next((index for index in range(0, len(value) - 1, 2)
                if value[index:index + 2] == b"\x00\x00"), len(value))
    return value[:end].decode("utf-16-le").strip()


def copy_result_text(hwnd: int, text: str) -> None:
    data = {CF_UNICODETEXT: (text + "\0").encode("utf-16-le")}
    with _prepared_restore(data) as handles, _opened_clipboard(hwnd, time.monotonic() + 0.10):
        if not _empty_clipboard() or not _set_clip(CF_UNICODETEXT, handles[CF_UNICODETEXT]):
            raise ct.WinError(ct.get_last_error())
        del handles[CF_UNICODETEXT]


class Clipboard:
    def __init__(self, hwnd: int) -> None:
        self.hwnd = hwnd
        self._condition = Condition()
        self._generation = 0
        self.available = bool(_add_clip_listener(hwnd))

    def close(self) -> None:
        if self.available:
            _remove_clip_listener(self.hwnd)
            self.available = False

    def notify(self) -> None:
        with self._condition:
            self._generation += 1
            self._condition.notify_all()

    def _wait_update(self, generation: int, delay: float) -> int:
        with self._condition:
            if generation == self._generation:
                self._condition.wait(delay)
            return self._generation

    def copy_selection(self, source: SourceWindow, activity, active) -> Selection:
        if not self.available:
            return Selection(reason="系统剪贴板监听不可用。")
        try:
            return self._copy_selection(source, activity, active)
        except TimeoutError:
            return Selection(reason="剪贴板繁忙或复制超时。")
        except (OSError, ValueError):
            return Selection(reason="无法安全读取或恢复当前剪贴板。")

    def _copy_selection(self, source: SourceWindow, activity, active) -> Selection:
        original_activity = activity()
        with _opened_clipboard(self.hwnd, time.monotonic() + 0.15):
            formats = _formats()
            snapshot = {format_id: _clipboard_bytes(format_id) for format_id in formats if format_id in _SAFE_FORMATS}
            sequence = _clip_sequence()
        # If the prior clipboard only held unsupported data, keep the new copy instead of clearing it.
        restore = bool(snapshot) or not formats
        with _prepared_restore(snapshot) as handles:
            generation = self._generation
            if (not active() or not source.still_foreground() or modifiers_down() or key_down(0x43)
                    or _clip_sequence() != sequence or activity() != original_activity):
                return Selection(reason="取词期间窗口、按键或剪贴板发生变化。")
            if not _copy_keys():
                return Selection(reason="当前窗口无法接收模拟复制，请手动输入或截图。")
            deadline = time.monotonic() + 0.55
            notified = False
            while time.monotonic() < deadline and active() and activity() == original_activity:
                if _clip_sequence() != sequence or notified:
                    with _opened_clipboard(self.hwnd, deadline):
                        if (time.monotonic() >= deadline or not active()
                                or activity() != original_activity or not source.still_foreground()):
                            break
                        try:
                            text = _unicode_text(_formats())
                        except (ValueError, OSError):
                            text = ""
                        observed = _clip_sequence()  # Rendering can itself advance the sequence.
                        if observed != sequence:
                            if (activity() != original_activity or not active()
                                    or not source.still_foreground() or _clip_sequence() != observed
                                    or time.monotonic() >= deadline):
                                return Selection(reason="复制期间剪贴板或前台窗口发生变化。")
                            if restore:
                                if not _empty_clipboard():
                                    raise ct.WinError(ct.get_last_error())
                                for format_id, handle in tuple(handles.items()):
                                    if not _set_clip(format_id, handle):
                                        raise ct.WinError(ct.get_last_error())
                                    del handles[format_id]  # Windows now owns this allocation.
                            if len(text) > MAX_TEXT:
                                return Selection(reason="选区太长，请缩小选区。")
                            return Selection(text, "" if text else "没有取得可翻译的文字。")
                next_generation = self._wait_update(generation, max(0, min(0.02, deadline - time.monotonic())))
                notified = next_generation != generation
                generation = next_generation
        return Selection(reason="没有取得选区，或复制期间检测到其他输入。")


def take_selection(source: SourceWindow, clipboard: Clipboard, *, allow_copy: bool,
                   activity, active) -> Selection:
    deadline = time.monotonic() + 0.9
    while modifiers_down() and time.monotonic() < deadline and source.still_foreground() and active():
        time.sleep(0.015)
    if not active() or modifiers_down() or not source.still_foreground():
        return Selection(reason="取词前已切换窗口或仍有修饰键按下。")
    original_activity = activity()
    result = uia_selection(source)
    if not active() or not source.still_foreground() or activity() != original_activity:
        return Selection(reason="取词期间窗口或输入发生变化。")
    if not result.unavailable:
        return result
    if not allow_copy or not source.process or source.process in MANUAL_COPY_APPS:
        return Selection(reason="当前应用不支持直接读取选区，且已禁用模拟复制。")
    target_elevated = _elevated(source.pid)
    if target_elevated is None or (target_elevated and not _elevated(os.getpid())):
        return Selection(reason="无法向此权限级别的窗口模拟复制。")
    return clipboard.copy_selection(source, activity, active)

