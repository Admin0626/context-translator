"""Windows tray application and translation request lifecycle."""
from __future__ import annotations

import asyncio
from concurrent.futures import Future
from dataclasses import dataclass, replace
from threading import Event, Thread
from uuid import uuid4
import sys
import time

import httpx
from PySide6.QtCore import QObject, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QColor, QFont, QImage, QPainter
from PySide6.QtWidgets import QApplication, QMessageBox, QWidget

from cache import TranslationCache, translation_key
from config import ConfigError, ConfigStore, Settings, match_rule
from hooks import InputEvents, NativeEvents, PointerEvent
from translator import Context, TranslationError, stream_translation
from ui_popup import (InputCard, ResultCard, ScreenshotOverlay, SelectionIcon, contains_pixel,
                      crop_selection, encode_png, place_near, tray_icon)
from ui_settings import SettingsDialog, Tray
from win_context import (Clipboard, MAX_TEXT, Selection, SourceWindow, cursor_position,
                         double_click_time, foreground_window, get_foreground, is_taskbar,
                         single_instance, system_metric, take_selection)


class NetworkWorker(QObject):
    delta = Signal(str, str)
    finished = Signal(str, str)

    def __init__(self) -> None:
        super().__init__()
        self._loop = asyncio.new_event_loop()
        self._client = None
        self._thread = Thread(target=self._serve, name="translation-http", daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_forever()
        finally:
            pending = asyncio.all_tasks(self._loop)
            for task in pending:
                task.cancel()
            if pending:
                self._loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            if self._client:
                self._loop.run_until_complete(self._client.aclose())
            self._loop.run_until_complete(self._loop.shutdown_asyncgens())
            self._loop.run_until_complete(self._loop.shutdown_default_executor())
            self._loop.close()

    async def _request(self, request_id, endpoint, key, context, text, image, retry, explanation_of) -> None:
        try:
            png = await asyncio.to_thread(encode_png, image) if isinstance(image, QImage) else image
            if self._client is None:
                self._client = httpx.AsyncClient(timeout=httpx.Timeout(25, connect=8))
            async for part in stream_translation(self._client, endpoint, key, context, text=text, png=png,
                                                 retry=retry, explanation_of=explanation_of):
                self.delta.emit(request_id, part)
            self.finished.emit(request_id, "")
        except (TranslationError, ValueError) as error:
            self.finished.emit(request_id, str(error))
        except Exception:
            self.finished.emit(request_id, "翻译任务异常，请检查接口设置后重试。")

    def start(self, request_id, endpoint, key, context, *, text=None, image=None, retry=False,
              explanation_of=None):
        return asyncio.run_coroutine_threadsafe(
            self._request(request_id, endpoint, key, context, text, image, retry, explanation_of), self._loop,
        )

    def close(self) -> None:
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=0.8)


@dataclass(frozen=True)
class Trigger:
    source: SourceWindow | None
    context: Context
    point: tuple[int, int]


@dataclass
class CardState:
    card: ResultCard
    context: Context
    text: str | None
    image: QImage | None
    active_request: str | None = None
    explanation_complete: bool = False


@dataclass(frozen=True)
class RunningRequest:
    future: Future
    state: CardState | None = None
    explanation: bool = False
    previous_text: str | None = None
    cache_key: str | None = None


class Controller(QObject):
    selection_ready = Signal(object, object, object, bool)

    def __init__(self, app: QApplication, store: ConfigStore | None = None) -> None:
        super().__init__()
        self.app = app
        self.store = store or ConfigStore()
        self.cache = TranslationCache(self.store.directory / "cache.sqlite3")
        self.settings, self.rules = Settings(), {}
        self._config_loaded = False
        self._startup_messages = []
        try:
            self.settings = self.store.load()
            self._config_loaded = True
        except ConfigError as error:
            self._startup_messages.append(str(error))
        try:
            self.rules = self.store.load_rules()
        except ConfigError as error:
            self._startup_messages.append(str(error))

        self._quitting = False
        self._last_foreground = None
        self._last_external = None
        self._mouse_down = None
        self._last_click = None
        self._icon_trigger = None
        self._capture_trigger = None
        self._capture_ticket = None
        self._hidden_for_capture = []
        self._take_ticket = None
        self._take_cancel = None
        self._input_card = None
        self._dialog = None
        self._transient = None
        self._cards: dict[str, CardState] = {}
        self._requests: dict[str, RunningRequest] = {}
        self._test_request = None
        self._test_reply = ""

        self._message_window = QWidget()
        self.clipboard = Clipboard(int(self._message_window.winId()))
        self.native = NativeEvents(self._on_hotkey, self.clipboard.notify, self._native_display_change)
        self.app.installNativeEventFilter(self.native)
        self._startup_messages.extend(self.native.configure(self.settings.hotkeys, allow_partial=True))
        self.inputs = InputEvents()
        self.inputs.pointer.connect(self._on_pointer, Qt.ConnectionType.QueuedConnection)
        self.inputs.key.connect(self._on_key, Qt.ConnectionType.QueuedConnection)
        self.selection_ready.connect(self._selection_done, Qt.ConnectionType.QueuedConnection)
        try:
            self.inputs.start()
        except (ImportError, OSError, RuntimeError):
            self._startup_messages.append("全局鼠标或键盘监听启动失败，请检查 pynput 后重启。")

        self.network = NetworkWorker()
        self.network.delta.connect(self._stream_delta, Qt.ConnectionType.QueuedConnection)
        self.network.finished.connect(self._stream_finished, Qt.ConnectionType.QueuedConnection)
        self.icon = SelectionIcon()
        self.icon.clicked.connect(self._icon_clicked)
        self.icon_timer = QTimer(self)
        self.icon_timer.setSingleShot(True)
        self.icon_timer.timeout.connect(self._hide_icon)
        self.overlay = ScreenshotOverlay()
        self.overlay.captured.connect(self._screenshot_captured)
        self.overlay.cancelled.connect(self._screenshot_ended)

        self.tray = Tray(self)
        self.tray.show()
        self.app.screenAdded.connect(self._screen_added)
        self.app.screenRemoved.connect(self._display_change)
        for screen in self.app.screens():
            self._watch_display(screen)
        self.foreground_timer = QTimer(self)
        self.foreground_timer.setInterval(80)
        self.foreground_timer.timeout.connect(self._poll_foreground)
        self.foreground_timer.start()
        self._poll_foreground()
        self.app.aboutToQuit.connect(self.close)
        if self._startup_messages:
            QTimer.singleShot(250, self, self._show_startup_messages)

    def _show_startup_messages(self) -> None:
        self.tray.notice("\n".join(self._startup_messages), error=True)

    @staticmethod
    def _point() -> tuple[int, int]:
        try:
            return cursor_position()
        except OSError:
            return 0, 0

    def _poll_foreground(self) -> None:
        hwnd = get_foreground()
        if self._icon_trigger and hwnd != self._icon_trigger.source.hwnd:
            self._hide_icon()
        if hwnd == self._last_foreground:
            return
        self._last_foreground = hwnd
        if hwnd and not is_taskbar(hwnd):
            if source := foreground_window(hwnd):
                self._last_external = source

    def _source_from_tray(self) -> SourceWindow | None:
        hwnd = get_foreground()
        if hwnd and not is_taskbar(hwnd):
            if source := foreground_window(hwnd):
                return source
        previous = self._last_external
        if previous:
            source = foreground_window(previous.hwnd)
            if source and source.pid == previous.pid:
                return source
        return None

    def _trigger(self, source: SourceWindow | None, point: tuple[int, int] | None = None) -> Trigger:
        context = Context(source.process, source.title, match_rule(self.rules, source.process)) if source else Context()
        return Trigger(source, context, self._point() if point is None else point)

    def _watch_display(self, screen) -> None:
        screen.geometryChanged.connect(self._display_change)
        screen.logicalDotsPerInchChanged.connect(self._display_change)

    def _screen_added(self, screen) -> None:
        self._display_change()
        self._watch_display(screen)

    def _native_display_change(self) -> None:
        QTimer.singleShot(0, self, self._display_change)

    def _display_change(self, *_args) -> None:
        if self._capture_trigger:
            self.cancel_screenshot()

    def _watch_keys(self) -> None:
        self.inputs.watch_keys(bool(self._icon_trigger or self._transient or self._capture_trigger or self._take_ticket))

    def _hide_icon(self) -> None:
        self.icon_timer.stop()
        self._icon_trigger = None
        self.icon.hide()
        self._watch_keys()

    def _icon_clicked(self) -> None:
        trigger = self._icon_trigger
        self._hide_icon()
        if trigger and trigger.source.still_foreground():
            self._request_selection(trigger, fallback_to_input=False)

    def _on_hotkey(self, action: str) -> None:
        if self._quitting:
            return
        if action == "toggle":
            self.toggle_selection()
            return
        if self._capture_trigger:
            return
        trigger = self._trigger(foreground_window())
        if action == "text":
            self._request_selection(trigger, fallback_to_input=True)
        elif action == "screenshot":
            self.begin_screenshot(trigger)

    @Slot(bool)
    def _on_key(self, escape: bool) -> None:
        if self._icon_trigger:
            self._hide_icon()
        if escape:
            if self._capture_trigger:
                self.cancel_screenshot()
            elif self._input_card and self._input_card.isActiveWindow():
                self._input_card.close()
            elif self._transient:
                self._transient.close()

    @Slot(object)
    def _on_pointer(self, event: PointerEvent) -> None:
        if self._quitting or self._capture_trigger:
            return
        if event.kind == "scroll":
            self._hide_icon()
            self._mouse_down = self._last_click = None
            return
        if event.kind == "down":
            if self._transient and not contains_pixel(self._transient, event.point):
                self._transient.close()
            if contains_pixel(self.icon, event.point):
                self._mouse_down = self._last_click = None
                return
            self._hide_icon()
            over_app = contains_pixel(self._input_card, event.point) or any(
                contains_pixel(state.card, event.point) for state in self._cards.values()
            )
            if self.settings.selection_enabled and event.left and not over_app:
                self._mouse_down = event
            else:
                self._mouse_down = self._last_click = None
            return
        if not event.left or not self._mouse_down:
            return
        pressed = self._mouse_down
        self._mouse_down = None
        x, y = event.point
        drag = max(abs(pressed.point[0] - x), abs(pressed.point[1] - y)) >= 8
        previous, self._last_click = self._last_click, (None if drag else event)
        double_click = bool(previous and event.when - previous.when <= double_click_time() / 1000
                            and abs(previous.point[0] - x) <= max(2, system_metric(36) // 2)
                            and abs(previous.point[1] - y) <= max(2, system_metric(37) // 2))
        if not (drag or double_click) or time.monotonic() - event.when > 0.4:
            return
        if double_click:
            self._last_click = None
        source = foreground_window()
        if not source or not source.process or is_taskbar(source.hwnd):
            return
        trigger = self._trigger(source, event.point)
        if not trigger.context.rule.blacklist:
            self._icon_trigger = trigger
            try:
                self.icon.show_at(event.point)
            except OSError:
                self._icon_trigger = None
            else:
                self.icon_timer.start(3000)
            self._watch_keys()

    def _request_selection(self, trigger: Trigger, *, fallback_to_input: bool) -> None:
        self._hide_icon()
        if self._take_ticket is not None:
            return
        if trigger.source is None:
            if fallback_to_input:
                self._open_input(trigger)
            return
        ticket = object()
        cancel = Event()
        self._take_ticket = ticket
        self._take_cancel = cancel
        self._watch_keys()

        def read_selection():
            try:
                selection = take_selection(trigger.source, self.clipboard,
                                           allow_copy=trigger.context.rule.allow_copy,
                                           activity=self.inputs.activity, active=lambda: not cancel.is_set())
            except Exception:
                selection = Selection(reason="取词失败，请手动输入或截图。")
            self.selection_ready.emit(ticket, trigger, selection, fallback_to_input)

        Thread(target=read_selection, name="text-selection", daemon=True).start()

    @Slot(object, object, object, bool)
    def _selection_done(self, ticket, trigger: Trigger, selection: Selection, fallback_to_input: bool) -> None:
        if ticket is not self._take_ticket:
            return
        cancelled = self._take_cancel.is_set()
        self._take_ticket = self._take_cancel = None
        self._watch_keys()
        if cancelled or self._quitting:
            return
        if selection.text:
            self._translate(trigger, text=selection.text)
        elif fallback_to_input:
            self._open_input(trigger, selection.reason, activate=trigger.source.still_foreground())

    def _cancel_selection(self) -> None:
        if self._take_cancel:
            self._take_cancel.set()

    def input_from_tray(self) -> None:
        self._cancel_selection()
        self._open_input(self._trigger(self._source_from_tray()))

    def _open_input(self, trigger: Trigger, reason: str = "", *, activate: bool = True) -> None:
        self._hide_icon()
        if self._input_card:
            self._input_card.close()
        card = InputCard(reason)
        self._input_card = card

        def submit(text):
            if len(text) > MAX_TEXT:
                card.status.setText("文本太长，请缩短后再试。")
                return
            card.close()
            self._translate(trigger, text=text)

        card.submitted.connect(submit)
        card.closed.connect(self._input_closed)
        if activate:
            card.show_at(trigger.point)
        else:
            # A different app has focus now. Leave the input card available without taking it.
            card.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
            place_near(card, trigger.point)
            card.show()
            card.raise_()

    def _input_closed(self) -> None:
        self._input_card = None

    def screenshot_from_tray(self) -> None:
        self.begin_screenshot(self._trigger(self._source_from_tray()))

    def begin_screenshot(self, trigger: Trigger) -> None:
        if self._capture_trigger:
            return
        self._cancel_selection()
        self._hide_icon()
        self._mouse_down = self._last_click = None
        self._capture_trigger = trigger
        self._capture_ticket = ticket = object()
        cards = [state.card for state in self._cards.values()]
        self._hidden_for_capture = [card for card in [*cards, self._input_card]
                                    if card and card.isVisible()]
        for card in self._hidden_for_capture:
            card.hide()
        self._watch_keys()
        QTimer.singleShot(45 if self._hidden_for_capture else 0, self, lambda: self._freeze(ticket))

    def _freeze(self, ticket) -> None:
        if self._capture_ticket is not ticket:
            return
        try:
            self.overlay.show()
        except (OSError, ValueError) as error:
            self._screenshot_ended()
            self.tray.notice(str(error), error=True)

    def _screenshot_captured(self, frames, selection) -> None:
        trigger = self._capture_trigger
        self._screenshot_ended()
        if trigger:
            try:
                image = crop_selection(frames, selection)
            except ValueError as error:
                self.tray.notice(str(error), error=True)
            else:
                self._translate(replace(trigger, point=self._point()), image=image)

    def _screenshot_ended(self) -> None:
        self._capture_trigger = self._capture_ticket = None
        visible_cards = {state.card for state in self._cards.values()}
        for card in self._hidden_for_capture:
            if card in visible_cards or card is self._input_card:
                previous = card.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
                card.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
                card.show()
                card.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, previous)
        self._hidden_for_capture.clear()
        self._watch_keys()

    def cancel_screenshot(self) -> None:
        if self.overlay.active:
            self.overlay.cancel()
        elif self._capture_trigger:
            self._screenshot_ended()

    def _translate(self, trigger: Trigger, *, text=None, image=None) -> str:
        if self._transient:
            self._transient.close()
        card_id = uuid4().hex
        card = ResultCard(trigger.context.process, screenshot=image is not None)
        state = CardState(card, trigger.context, text, image)
        self._cards[card_id] = state
        self._transient = card
        card.closed.connect(lambda: self._card_closed(card_id))
        card.pin_changed.connect(lambda pinned: self._card_pinned(card_id, pinned))
        card.retry_requested.connect(lambda: self._start_card_request(state, retry=True))
        card.explanation_requested.connect(lambda: self._request_explanation(state))
        place_near(card, trigger.point)
        card.show()
        card.raise_()
        self._watch_keys()
        self._start_card_request(state)
        return card_id

    def _request_explanation(self, state: CardState) -> None:
        if state.active_request or state.explanation_complete:
            return
        if translation := state.card.output.toPlainText().strip():
            self._start_card_request(state, explanation_of=translation)

    def _start_card_request(self, state: CardState, *, retry: bool = False,
                            explanation_of: str | None = None) -> None:
        card = state.card
        explanation = explanation_of is not None
        cache = getattr(self, "cache", None)
        cacheable = (cache is not None and state.image is None and not explanation
                     and bool(state.text and state.text.strip()))
        cache_key = None
        try:
            if cacheable and not retry:
                lookup_key = translation_key(self.settings.text, state.context, state.text)
                if translated := cache.get(lookup_key):
                    self._cancel_card_request(state)
                    state.explanation_complete = False
                    card.begin_translation(False)
                    card.append(translated)
                    card.explanation_button.setEnabled(True)
                    card.set_status("已命中本地缓存")
                    return
            endpoint, key = self.store.resolve(self.settings, state.image is not None)
            if cacheable:
                cache_key = translation_key(endpoint, state.context, state.text)
        except (ConfigError, OSError) as error:
            card.set_status(f"{error}请从托盘打开设置。", explanation=explanation)
            return
        self._cancel_card_request(state)
        previous_text = card.output.toPlainText() if retry else None
        if explanation:
            card.explanation.clear()
            card.set_status("正在生成译法说明…", explanation=True)
        else:
            state.explanation_complete = False
            card.begin_translation(retry)
        request_id = uuid4().hex
        future = self.network.start(request_id, endpoint, key, state.context, text=state.text, image=state.image,
                                    retry=retry, explanation_of=explanation_of)
        self._requests[request_id] = RunningRequest(future, state, explanation, previous_text, cache_key)
        state.active_request = request_id

    def _cancel_card_request(self, state: CardState) -> None:
        if request := self._requests.pop(state.active_request, None):
            request.future.cancel()
        state.active_request = None

    def _card_closed(self, card_id: str) -> None:
        state = self._cards.pop(card_id, None)
        if state is None:
            return
        if state.card is self._transient:
            self._transient = None
        self._cancel_card_request(state)
        self._watch_keys()

    def _card_pinned(self, card_id: str, pinned: bool) -> None:
        card = self._cards[card_id].card
        if pinned and self._transient is card:
            self._transient = None
        if not pinned:
            if self._transient and self._transient is not card:
                self._transient.close()
            self._transient = card
        self._watch_keys()

    @Slot(str, str)
    def _stream_delta(self, request_id: str, part: str) -> None:
        if request_id == self._test_request:
            self._test_reply = (self._test_reply + part)[:140]
        elif (request := self._requests.get(request_id)) and request.state:
            card = request.state.card
            card.append(part, explanation=request.explanation)
            if not request.explanation and request.previous_text is None:
                card.set_status("正在翻译…")

    @Slot(str, str)
    def _stream_finished(self, request_id: str, error: str) -> None:
        request = self._requests.pop(request_id, None)
        if request_id == self._test_request:
            self._test_request = None
            if self._dialog:
                self._dialog.test_finished(error or f"测试通过。接口返回  {self._test_reply.strip()}")
            self._test_reply = ""
        elif request and request.state:
            state = request.state
            state.active_request = None
            card = state.card
            if request.explanation:
                state.explanation_complete = not error
                if error and not card.explanation.document().isEmpty():
                    error = f"说明未完整返回。{error}"
                card.set_status(error or "译法说明已生成", explanation=True)
                return
            translated = card.output.toPlainText()
            card.explanation_button.setEnabled(bool(translated.strip()))
            if error:
                status = f"译文未完整返回。{error}" if translated.strip() else error
            else:
                if request.cache_key and translated.strip():
                    self.cache.put(request.cache_key, translated)
                    if self._dialog:
                        self._dialog.refresh_cache_count()
                normalized = translated.split()
                if state.text is not None and normalized == state.text.split():
                    status = "译文与原文相同。可查看译法说明。"
                elif request.previous_text and normalized == request.previous_text.split():
                    status = "重译结果与上次相同。可查看译法说明。"
                else:
                    status = "翻译完成"
            card.set_status(status)

    def toggle_selection(self) -> None:
        self._hide_icon()
        self._mouse_down = self._last_click = None
        enabled = not self.settings.selection_enabled
        settings = replace(self.settings, selection_enabled=enabled)
        if self._config_loaded:
            try:
                self.store.save(settings)
            except OSError as error:
                self.tray.notice(f"本次切换已生效，无法保存设置。{error}", error=True)
        self.settings = settings
        self.tray.set_selection(enabled)

    def save_hotkeys(self, values: dict[str, str]) -> None:
        settings = replace(self.settings, hotkeys=values)
        self.native.configure(values, persist=lambda: self.store.save(settings))
        self.settings = settings
        self._config_loaded = True

    def save_api(self, settings: Settings, new_keys: dict[str, str]) -> None:
        self.store.save_api(settings, new_keys)
        self.settings = settings
        self._config_loaded = True

    def save_rules(self, rules) -> None:
        self.store.save_rules(rules)
        self.rules = rules
        self._hide_icon()

    def show_settings(self) -> None:
        self._hide_icon()
        if self._dialog is None:
            self._dialog = SettingsDialog(self)
            self._dialog.closed.connect(self._settings_closed)
        self._dialog.show()
        self._dialog.raise_()
        self._dialog.activateWindow()

    def _settings_closed(self) -> None:
        if self._test_request:
            if request := self._requests.pop(self._test_request, None):
                request.future.cancel()
            self._test_request = None
            self._test_reply = ""
        self._dialog = None

    def test_api(self, settings: Settings, keys: dict[str, str], *, image: bool) -> None:
        endpoint, key = self.store.resolve(settings, image, keys)
        png = None
        if image:
            sample = QImage(400, 160, QImage.Format.Format_RGB32)
            sample.fill(QColor("white"))
            with QPainter(sample) as painter:
                painter.setFont(QFont("Segoe UI", 24))
                painter.setPen(QColor("#173052"))
                painter.drawText(sample.rect(), Qt.AlignmentFlag.AlignCenter, "File   Edit   View")
            try:
                png = encode_png(sample)
            except ValueError as error:
                raise ConfigError(str(error)) from error
        if self._test_request:
            if previous := self._requests.pop(self._test_request, None):
                previous.future.cancel()
        request_id = uuid4().hex
        self._test_request = request_id
        self._test_reply = ""
        future = self.network.start(request_id, endpoint, key, Context(),
                                    text=None if image else "Save changes?", image=png)
        self._requests[request_id] = RunningRequest(future)

    def close(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        self._cancel_selection()
        self.foreground_timer.stop()
        self.cancel_screenshot()
        self._hide_icon()
        self.inputs.close()
        self.native.close()
        self.app.removeNativeEventFilter(self.native)
        self.clipboard.close()
        for request in self._requests.values():
            request.future.cancel()
        self.network.close()
        self.tray.hide()


def main() -> int:
    app = QApplication([sys.argv[0]])
    app.setApplicationName("Context Translator")
    app.setWindowIcon(tray_icon())
    app.setQuitOnLastWindowClosed(False)
    try:
        with single_instance() as acquired:
            if not acquired:
                QMessageBox.information(None, "上下文翻译", "上下文翻译已在运行，请从系统托盘打开。")
                return 0
            controller = Controller(app)
            if "--settings" in sys.argv[1:]:
                QTimer.singleShot(0, controller, controller.show_settings)
            return app.exec()
    except OSError as error:
        QMessageBox.critical(None, "上下文翻译", f"程序启动失败。{error}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

