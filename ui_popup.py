"""Selection trigger, result cards, quick input, and frozen screenshot overlays."""
from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QByteArray, QBuffer, QIODevice, QPoint, QRect, QRectF, Qt, QTimer, Signal, QObject
from PySide6.QtGui import QColor, QGuiApplication, QIcon, QImage, QPainter, QPen, QPixmap, QTextCursor, QFont
from PySide6.QtWidgets import (QFrame, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QStackedWidget,
                               QVBoxLayout, QWidget)

from win_context import PixelRect, copy_result_text, cursor_position, physical_monitors, window_rect


FRAME_FLAGS = Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
PASSIVE_FLAGS = FRAME_FLAGS | Qt.WindowType.WindowDoesNotAcceptFocus

CARD_STYLE = """
QFrame#card { background: #f9fbff; border: 1px solid #bbcce1; border-radius: 14px; }
QLabel { color: #18304c; }
QLabel#source { font-size: 14px; font-weight: 650; }
QLabel#status { color: #445b74; font-size: 12px; }
QPushButton {
    background: #edf3fc; color: #193a63; border: 1px solid #c6d6ec;
    border-radius: 6px; padding: 4px 9px;
}
QPushButton:hover { background: #dbe9fc; }
QPushButton:checked { background: #235ba2; color: white; }
QPushButton:disabled { color: #718399; }
QPlainTextEdit { background: white; color: #142a43; border: 1px solid #d1ddeb; border-radius: 8px; padding: 7px; }
"""


def tray_icon(paused: bool = False) -> QIcon:
    pixmap = QPixmap(48, 48)
    pixmap.fill(Qt.GlobalColor.transparent)
    with QPainter(pixmap) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setBrush(QColor("#586679" if paused else "#235ba2"))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(QRect(1, 1, 46, 46), 11, 11)
        font = QFont("Microsoft YaHei UI")
        font.setPixelSize(28)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(Qt.GlobalColor.white)
        painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, "译")
    return QIcon(pixmap)


def place_near(widget: QWidget, point: tuple[int, int], *, offset: int = 14) -> None:
    screens = QGuiApplication.screens()
    try:
        monitors = physical_monitors()
    except OSError:
        monitors = {}
    for screen in screens:
        physical = monitors.get(screen.name().casefold())
        if physical and physical.left <= point[0] < physical.right and physical.top <= point[1] < physical.bottom:
            break
    else:
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return
        physical = monitors.get(screen.name().casefold())
    geometry = screen.geometry()
    usable = screen.availableGeometry()
    if physical:
        ratio = screen.devicePixelRatio()
        anchor = geometry.topLeft() + QPoint(round((point[0] - physical.left) / ratio),
                                             round((point[1] - physical.top) / ratio))
    else:
        anchor = usable.center()
    widget.setScreen(screen)
    widget.adjustSize()
    width, height = widget.width(), widget.height()
    x, y = anchor.x() + offset, anchor.y() + offset
    if x + width > usable.right() + 1:
        x = anchor.x() - width - offset
    if y + height > usable.bottom() + 1:
        y = anchor.y() - height - offset
    widget.move(max(usable.left(), min(x, usable.right() + 1 - width)),
                max(usable.top(), min(y, usable.bottom() + 1 - height)))


def contains_pixel(widget: QWidget | None, point: tuple[int, int]) -> bool:
    if widget is None or not widget.isVisible():
        return False
    rect = window_rect(int(widget.winId()))
    return bool(rect and rect.left <= point[0] < rect.right and rect.top <= point[1] < rect.bottom)


class SelectionIcon(QPushButton):
    def __init__(self) -> None:
        super().__init__("译")
        self.setWindowFlags(PASSIVE_FLAGS)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAccessibleName("翻译当前选区")
        self.setToolTip("翻译当前选区")
        self.setFixedSize(38, 38)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet("QPushButton { background: #235ba2; color: white; border: 1px solid #eef5ff;"
                           "border-radius: 10px; font-size: 17px; font-weight: bold; }"
                           "QPushButton:hover { background: #3276c7; }")

    def show_at(self, point: tuple[int, int]) -> None:
        place_near(self, point, offset=9)
        self.show()
        self.raise_()


class _DragLabel(QLabel):
    def __init__(self, text: str, window: QWidget) -> None:
        super().__init__(text)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setObjectName("source")
        self.setCursor(Qt.CursorShape.SizeAllCursor)
        self.window_to_move = window
        self.drag_offset = None

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.drag_offset = event.globalPosition().toPoint() - self.window_to_move.pos()
            event.accept()

    def mouseMoveEvent(self, event):
        if self.drag_offset is not None:
            self.window_to_move.move(event.globalPosition().toPoint() - self.drag_offset)

    def mouseReleaseEvent(self, event):
        self.drag_offset = None
        event.accept()


class _Card(QWidget):
    def __init__(self, flags) -> None:
        super().__init__(None, flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        frame = QFrame()
        frame.setObjectName("card")
        outer.addWidget(frame)
        self.layout_card = QVBoxLayout(frame)
        self.layout_card.setContentsMargins(13, 11, 13, 10)
        self.layout_card.setSpacing(8)
        self.setStyleSheet(CARD_STYLE)

    def header(self, label: str) -> QHBoxLayout:
        row = QHBoxLayout()
        row.addWidget(_DragLabel(label, self), 1)
        self.layout_card.addLayout(row)
        return row

    def footer(self, text: str = "") -> QLabel:
        label = QLabel(text)
        label.setObjectName("status")
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        self.layout_card.addWidget(label)
        return label


class ResultCard(_Card):
    closed = Signal()
    pin_changed = Signal(bool)
    retry_requested = Signal()
    explanation_requested = Signal()

    def __init__(self, process: str, *, screenshot: bool = False) -> None:
        super().__init__(PASSIVE_FLAGS)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setWindowTitle("翻译结果")
        self.setFixedSize(434, 294)
        label = process or "快速翻译"
        row = self.header(f"{label} · 截图" if screenshot else label)
        self.pin_button = QPushButton("固定")
        self.pin_button.setCheckable(True)
        self.pin_button.setToolTip("固定结果卡片")
        self.pin_button.toggled.connect(self._pinned)
        row.addWidget(self.pin_button)
        self.copy_button = QPushButton("复制译文")
        self.copy_button.setEnabled(False)
        self.copy_button.clicked.connect(self.copy)
        row.addWidget(self.copy_button)
        close = QPushButton("关闭")
        close.clicked.connect(self.close)
        row.addWidget(close)
        self.output = QPlainTextEdit()
        self.output.setReadOnly(True)
        self.output.setAccessibleName("译文")
        self.explanation = QPlainTextEdit()
        self.explanation.setReadOnly(True)
        self.explanation.setAccessibleName("译法说明")
        self.pages = QStackedWidget()
        self.pages.addWidget(self.output)
        self.pages.addWidget(self.explanation)
        self.layout_card.addWidget(self.pages, 1)
        actions = QHBoxLayout()
        self.retry_button = QPushButton("重新翻译")
        self.retry_button.clicked.connect(self.retry_requested.emit)
        actions.addWidget(self.retry_button)
        self.explanation_button = QPushButton("译法说明")
        self.explanation_button.setCheckable(True)
        self.explanation_button.setEnabled(False)
        self.explanation_button.toggled.connect(self._toggle_explanation)
        actions.addWidget(self.explanation_button)
        actions.addStretch()
        self.layout_card.addLayout(actions)
        self.status = self.footer()
        self._translation_status = self._explanation_status = ""
        self.copy_timer = QTimer(self)
        self.copy_timer.setSingleShot(True)
        self.copy_timer.timeout.connect(lambda: self.copy_button.setText("复制译文"))

    @property
    def pinned(self) -> bool:
        return self.pin_button.isChecked()

    def _pinned(self, value: bool) -> None:
        self.pin_button.setText("已固定" if value else "固定")
        self.pin_changed.emit(value)

    def begin_translation(self, retry: bool) -> None:
        self.explanation_button.setChecked(False)
        self.explanation_button.setEnabled(False)
        self.explanation.clear()
        self._explanation_status = ""
        self.output.clear()
        self.copy_timer.stop()
        self.copy_button.setText("复制译文")
        self.copy_button.setEnabled(False)
        self.set_status("正在重新翻译…" if retry else "正在连接翻译接口…")

    def _toggle_explanation(self, show: bool) -> None:
        self.pages.setCurrentWidget(self.explanation if show else self.output)
        self.explanation_button.setText("返回译文" if show else "译法说明")
        self.status.setText(self._explanation_status if show else self._translation_status)
        if show:
            self.explanation_requested.emit()

    def set_status(self, text: str, *, explanation: bool = False) -> None:
        if explanation:
            self._explanation_status = text
        else:
            self._translation_status = text
        if self.explanation_button.isChecked() == explanation:
            self.status.setText(text)

    def append(self, text: str, *, explanation: bool = False) -> None:
        editor = self.explanation if explanation else self.output
        scrollbar = editor.verticalScrollBar()
        was_at_bottom = scrollbar.value() >= scrollbar.maximum()
        cursor = QTextCursor(editor.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText(text)
        if was_at_bottom:
            scrollbar.setValue(scrollbar.maximum())
        if not explanation:
            self.copy_button.setEnabled(True)

    def copy(self) -> None:
        try:
            copy_result_text(int(self.winId()), self.output.toPlainText())
        except OSError:
            self.copy_button.setText("复制失败")
        else:
            self.copy_button.setText("已复制")
        self.copy_timer.start(1400)

    def closeEvent(self, event):
        self.closed.emit()
        super().closeEvent(event)


class InputCard(_Card):
    submitted = Signal(str)
    closed = Signal()

    def __init__(self, reason: str) -> None:
        super().__init__(FRAME_FLAGS)
        self.setWindowTitle("快捷输入翻译")
        self.setFixedSize(434, 267)
        row = self.header("快捷输入翻译")
        close = QPushButton("关闭")
        close.clicked.connect(self.close)
        row.addWidget(close)
        self.editor = QPlainTextEdit()
        self.editor.setPlaceholderText("输入或粘贴要翻译的文字")
        self.layout_card.addWidget(self.editor, 1)
        self.status = self.footer(reason)
        button = QPushButton("翻译   Ctrl+Enter")
        button.clicked.connect(self.submit)
        self.layout_card.addWidget(button)
        from PySide6.QtGui import QKeySequence, QShortcut
        for sequence in ("Ctrl+Return", "Ctrl+Enter"):
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.activated.connect(self.submit)

    def submit(self) -> None:
        if text := self.editor.toPlainText().strip():
            self.submitted.emit(text)
        else:
            self.status.setText("请输入要翻译的文字。")

    def show_at(self, point: tuple[int, int]) -> None:
        place_near(self, point)
        self.show()
        self.raise_()
        self.activateWindow()
        self.editor.setFocus(Qt.FocusReason.OtherFocusReason)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.close()
        else:
            super().keyPressEvent(event)

    def closeEvent(self, event):
        self.closed.emit()
        super().closeEvent(event)


@dataclass(frozen=True)
class ScreenFrame:
    rect: PixelRect
    image: QImage


_SCREEN_SIZE_TOLERANCE = 2


def _device_name(name: str) -> str:
    return "".join(name.casefold().split()).rstrip("\0").removeprefix("\\\\.\\")


def match_screen_rects(screens: list[tuple[str, QRect, float]],
                       monitors: dict[str, PixelRect]) -> list[PixelRect]:
    """Return one physical rectangle per Qt screen, in Qt screen order."""
    names = [name.casefold() for name, _, _ in screens]
    available = {name.casefold(): rect for name, rect in monitors.items()}
    matched = {}
    for index, name in enumerate(names):
        if name in available:
            matched[index] = available.pop(name)

    for index, name in enumerate(names):
        if index in matched:
            continue
        normalized = _device_name(name)
        device = next((key for key in available if _device_name(key) == normalized), None)
        if device is not None:
            matched[index] = available.pop(device)

    estimates = []
    for _, geometry, dpr in screens:
        # Qt on Windows scales screen sizes but keeps the physical desktop origins.
        left, top = geometry.x(), geometry.y()
        estimates.append(PixelRect(left, top, left + round(geometry.width() * dpr),
                                   top + round(geometry.height() * dpr)))

    remaining = [index for index in range(len(screens)) if index not in matched]
    if len(remaining) == len(available) == 1:
        matched[remaining[0]] = next(iter(available.values()))
    else:
        candidates = []
        for index in remaining:
            estimate = estimates[index]
            for device, rect in available.items():
                if (abs(estimate.width - rect.width) <= _SCREEN_SIZE_TOLERANCE
                        and abs(estimate.height - rect.height) <= _SCREEN_SIZE_TOLERANCE):
                    distance = (estimate.left - rect.left) ** 2 + (estimate.top - rect.top) ** 2
                    candidates.append((distance, index, device))
        for _, index, device in sorted(candidates):
            if index not in matched and device in available:
                matched[index] = available.pop(device)

    return [matched.get(index, estimate) for index, estimate in enumerate(estimates)]


def encode_png(image: QImage) -> bytes:
    data = QByteArray()
    buffer = QBuffer(data)
    if not buffer.open(QIODevice.OpenModeFlag.WriteOnly) or not image.save(buffer, "PNG"):
        raise ValueError("无法编码截图。")
    if data.size() > 15 * 1024 * 1024:
        raise ValueError("截图文件太大，请缩小框选范围。")
    return bytes(data)


def crop_selection(frames: tuple[ScreenFrame, ...], selection: PixelRect) -> QImage:
    if selection.width * selection.height > 32_000_000:
        raise ValueError("截图区域过大，请缩小框选范围。")
    image = QImage(selection.width, selection.height, QImage.Format.Format_RGB32)
    if image.isNull():
        raise ValueError("无法分配截图缓冲区。")
    image.fill(QColor("#202733"))
    with QPainter(image) as painter:
        for frame in frames:
            overlap = selection.intersection(frame.rect)
            if overlap:
                source = QRect(overlap.left - frame.rect.left, overlap.top - frame.rect.top,
                               overlap.width, overlap.height)
                dest = QPoint(overlap.left - selection.left, overlap.top - selection.top)
                painter.drawImage(dest, frame.image, source)
    return image


class _ScreenShade(QWidget):
    def __init__(self, screen, frame: ScreenFrame, manager: ScreenshotOverlay) -> None:
        super().__init__(None, FRAME_FLAGS)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAccessibleName("框选截图区域，按 Esc 取消")
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setScreen(screen)
        self.setGeometry(screen.geometry())
        self.frame = frame
        self.manager = manager

    def paintEvent(self, _event):
        with QPainter(self) as painter:
            painter.drawImage(self.rect(), self.frame.image)
            painter.fillRect(self.rect(), QColor(10, 20, 35, 122))
            if selection := self.manager.selection:
                rect = self.frame.rect
                sx, sy = self.width() / rect.width, self.height() / rect.height
                box = QRectF((selection.left - rect.left) * sx, (selection.top - rect.top) * sy,
                             selection.width * sx, selection.height * sy)
                painter.save()
                painter.setClipRect(box)
                painter.drawImage(self.rect(), self.frame.image)
                painter.restore()
                painter.setPen(QPen(QColor("#68b8ff"), 2))
                painter.drawRect(box)
            else:
                painter.setPen(Qt.GlobalColor.white)
                painter.drawText(self.rect().adjusted(0, 26, 0, 0),
                                 Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop,
                                 "拖动框选翻译区域    ·    Esc 取消")

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.manager.begin(cursor_position())
            event.accept()
        elif event.button() == Qt.MouseButton.RightButton:
            self.manager.cancel()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.manager.finish(cursor_position())
            event.accept()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.manager.cancel()
        else:
            super().keyPressEvent(event)


class ScreenshotOverlay(QObject):
    captured = Signal(object, object)
    cancelled = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.frames: tuple[ScreenFrame, ...] = ()
        self.shades = []
        self.start = None
        self.selection = None
        self.timer = QTimer(self)
        self.timer.setInterval(16)
        self.timer.timeout.connect(self._update_drag)

    @property
    def active(self) -> bool:
        return bool(self.shades)

    def show(self) -> None:
        monitors = physical_monitors()
        screens = QGuiApplication.screens()
        rects = match_screen_rects([(screen.name(), screen.geometry(), screen.devicePixelRatio())
                                    for screen in screens], monitors)
        screens_and_frames = []
        for screen, rect in zip(screens, rects):
            image = screen.grabWindow(0).toImage()
            if (image.isNull() or abs(image.width() - rect.width) > _SCREEN_SIZE_TOLERANCE
                    or abs(image.height() - rect.height) > _SCREEN_SIZE_TOLERANCE):
                raise ValueError("无法按物理分辨率抓取屏幕，请检查显示设置后重试。")
            image.setDevicePixelRatio(1)
            if image.size().width() != rect.width or image.size().height() != rect.height:
                image = image.copy(0, 0, rect.width, rect.height)
            screens_and_frames.append((screen, ScreenFrame(rect, image)))
        if not screens_and_frames:
            raise ValueError("没有可用的显示器。")
        self.frames = tuple(frame for _, frame in screens_and_frames)
        self.shades = [_ScreenShade(screen, frame, self) for screen, frame in screens_and_frames]
        for shade in self.shades:
            shade.show()
            shade.raise_()

    def begin(self, point: tuple[int, int]) -> None:
        self.start = point
        self._update_drag()
        self.timer.start()

    def _update_drag(self) -> None:
        if self.start is None:
            return
        try:
            rect = PixelRect.between(self.start, cursor_position())
        except OSError:
            self.cancel()
            return
        if rect != self.selection:
            self.selection = rect
            for shade in self.shades:
                shade.update()

    def finish(self, point: tuple[int, int]) -> None:
        if self.start is None:
            return
        selection = PixelRect.between(self.start, point)
        if selection.width < 5 or selection.height < 5:
            self.start = self.selection = None
            self.timer.stop()
            for shade in self.shades:
                shade.update()
            return
        frames = self.frames
        self._clear()
        self.captured.emit(frames, selection)

    def cancel(self) -> None:
        if self.active:
            self._clear()
            self.cancelled.emit()

    def _clear(self) -> None:
        self.timer.stop()
        self.start = self.selection = None
        for shade in self.shades:
            shade.hide()
            shade.deleteLater()
        self.shades.clear()
        self.frames = ()

