"""Win32 registered shortcuts and lightweight global input notifications."""
from __future__ import annotations

import ctypes as ct
from ctypes import wintypes as wt
from dataclasses import dataclass
from threading import Event
import time

from PySide6.QtCore import QAbstractNativeEventFilter, QObject, Signal

from config import ConfigError
from win_context import user32


_register = user32.RegisterHotKey
_register.argtypes = (wt.HWND, ct.c_int, wt.UINT, wt.UINT)
_register.restype = wt.BOOL
_unregister = user32.UnregisterHotKey
_unregister.argtypes = (wt.HWND, ct.c_int)
_unregister.restype = wt.BOOL

_MODIFIERS = {"ctrl": 0x0002, "alt": 0x0001, "shift": 0x0004, "win": 0x0008}
_SPECIAL_KEYS = {"space": 0x20, "tab": 0x09, "esc": 0x1B, "enter": 0x0D,
                 "pageup": 0x21, "pagedown": 0x22, "end": 0x23, "home": 0x24,
                 "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
                 "insert": 0x2D, "delete": 0x2E}
_SPECIAL_KEYS.update({f"f{index}": 0x6F + index for index in range(1, 25)})


def parse_hotkey(label: str) -> tuple[int, int]:
    parts = [part.strip().casefold() for part in label.split("+")]
    modifiers, key = parts[:-1], parts[-1]
    if not modifiers or len(set(modifiers)) != len(modifiers) or not set(modifiers) <= _MODIFIERS.keys():
        raise ConfigError(f"快捷键「{label}」需要 Ctrl、Alt、Shift、Win 中的一个或多个修饰键。")
    if len(key) == 1 and key.isascii() and key.isalnum():
        code = ord(key.upper())
    elif key in _SPECIAL_KEYS and key != "f12":
        code = _SPECIAL_KEYS[key]
    else:
        raise ConfigError(f"不支持快捷键「{label}」的主键。")
    return sum(_MODIFIERS[modifier] for modifier in modifiers), code


class NativeEvents(QAbstractNativeEventFilter):
    def __init__(self, hotkey, clipboard_updated, display_changed) -> None:
        super().__init__()
        self.hotkey = hotkey
        self.clipboard_updated = clipboard_updated
        self.display_changed = display_changed
        self._bindings: dict[tuple[int, int], int] = {}
        self._actions: dict[int, str] = {}
        self._next_id = 1

    def _bind(self, combo: tuple[int, int], label: str) -> int:
        event_id = self._next_id
        self._next_id += 1
        modifiers, key = combo
        if not _register(None, event_id, modifiers | 0x4000, key):  # MOD_NOREPEAT
            raise ConfigError(f"快捷键「{label}」已被占用或由系统保留。")
        return event_id

    def configure(self, labels: dict[str, str], *, allow_partial: bool = False,
                  persist=None) -> list[str]:
        actions, new, errors = {}, {}, []
        for action, label in labels.items():
            try:
                combo = parse_hotkey(label)
                if combo in new:
                    raise ConfigError(f"快捷键「{label}」重复。")
                event_id = self._bindings.get(combo) or self._bind(combo, label)
                new[combo] = event_id
                actions[event_id] = action
            except ConfigError as error:
                if allow_partial:
                    errors.append(str(error))
                    continue
                for added, event_id in new.items():
                    if added not in self._bindings:
                        _unregister(None, event_id)
                raise
        if persist is not None:
            try:
                persist()
            except OSError:
                for added, event_id in new.items():
                    if added not in self._bindings:
                        _unregister(None, event_id)
                raise
        for combo, event_id in self._bindings.items():
            if combo not in new:
                _unregister(None, event_id)
        self._bindings, self._actions = new, actions
        return errors

    def nativeEventFilter(self, event_type, message):
        if bytes(event_type) not in (b"windows_dispatcher_MSG", b"windows_generic_MSG"):
            return False, 0
        event = wt.MSG.from_address(int(message))
        if event.message == 0x0312:  # WM_HOTKEY
            action = self._actions.get(event.wParam)
            if action:
                self.hotkey(action)
                return True, 0
        elif event.message == 0x031D:  # WM_CLIPBOARDUPDATE
            self.clipboard_updated()
        elif event.message == 0x007E:  # WM_DISPLAYCHANGE
            self.display_changed()
        return False, 0

    def close(self) -> None:
        self.configure({})


@dataclass(frozen=True)
class PointerEvent:
    kind: str
    point: tuple[int, int]
    when: float
    left: bool = False


class InputEvents(QObject):
    pointer = Signal(object)
    key = Signal(bool)

    def __init__(self) -> None:
        super().__init__()
        self._keyboard_interest = Event()
        self._last_key = 0
        self._last_click = 0
        self._listeners = ()

    def start(self) -> None:
        from pynput import keyboard, mouse

        def clicked(x, y, button, pressed, injected):
            if not injected:
                if pressed:
                    self._last_click = time.monotonic_ns()
                self.pointer.emit(PointerEvent("down" if pressed else "up", (x, y),
                                               time.monotonic(), button == mouse.Button.left))

        def scrolled(x, y, _dx, _dy, injected):
            if not injected:
                self._last_click = time.monotonic_ns()
                self.pointer.emit(PointerEvent("scroll", (x, y), time.monotonic()))

        def pressed(key, injected):
            if not injected and self._keyboard_interest.is_set():
                self._last_key = time.monotonic_ns()
                self.key.emit(key == keyboard.Key.esc)

        self._listeners = (mouse.Listener(on_click=clicked, on_scroll=scrolled),
                           keyboard.Listener(on_press=pressed))
        for listener in self._listeners:
            listener.start()

    def watch_keys(self, value: bool) -> None:
        if value:
            self._keyboard_interest.set()
        else:
            self._keyboard_interest.clear()

    def activity(self) -> tuple[int, int]:
        return self._last_key, self._last_click

    def close(self) -> None:
        self._keyboard_interest.clear()
        for listener in self._listeners:
            listener.stop()

