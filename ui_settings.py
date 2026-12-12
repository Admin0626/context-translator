"""Tray menu and settings for the Windows desktop app."""
from __future__ import annotations

from dataclasses import asdict, replace
import json

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QCheckBox, QDialog, QFormLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
                               QMenu, QPlainTextEdit, QPushButton, QSystemTrayIcon, QTabWidget,
                               QVBoxLayout, QWidget)

from config import ConfigError, Endpoint, autostart_enabled, parse_rules, set_autostart
from ui_popup import tray_icon


class Tray(QSystemTrayIcon):
    def __init__(self, controller) -> None:
        super().__init__(tray_icon(), controller)
        self.menu = QMenu()
        self.toggle_action = self.menu.addAction("")
        self.toggle_action.triggered.connect(controller.toggle_selection)
        self.menu.addAction("截图翻译", controller.screenshot_from_tray)
        self.menu.addAction("快捷输入翻译", controller.input_from_tray)
        self.menu.addSeparator()
        self.menu.addAction("设置", controller.show_settings)
        self.menu.addAction("退出", controller.app.quit)
        self.setContextMenu(self.menu)
        self.activated.connect(self._activate)
        self.set_selection(controller.settings.selection_enabled)

    def _activate(self, reason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self.parent().input_from_tray()

    def set_selection(self, enabled: bool) -> None:
        self.toggle_action.setText("暂停自动划词提示" if enabled else "启用自动划词提示")
        self.setToolTip("上下文翻译 · 自动划词已启用" if enabled else "上下文翻译 · 自动划词已暂停")
        self.setIcon(tray_icon(paused=not enabled))

    def notice(self, message: str, *, error: bool = False) -> None:
        icon = QSystemTrayIcon.MessageIcon.Warning if error else QSystemTrayIcon.MessageIcon.Information
        self.showMessage("上下文翻译", message, icon, 4000)


class _EndpointFields(QGroupBox):
    def __init__(self, title: str, endpoint: Endpoint) -> None:
        super().__init__(title)
        form = QFormLayout(self)
        self.url = QLineEdit(endpoint.base_url)
        self.url.setPlaceholderText("https://api.openai.com/v1")
        self.model = QLineEdit(endpoint.model)
        self.model.setPlaceholderText("填写服务商给出的模型名")
        self.key = QLineEdit()
        self.key.setEchoMode(QLineEdit.EchoMode.Password)
        self.key.setPlaceholderText("留空时使用此接口已保存的密钥")
        form.addRow("接口地址", self.url)
        form.addRow("模型", self.model)
        form.addRow("API 密钥", self.key)

    def endpoint(self) -> Endpoint:
        return Endpoint(self.url.text().strip(), self.model.text().strip())


class SettingsDialog(QDialog):
    closed = Signal()

    def __init__(self, controller) -> None:
        super().__init__()
        self.controller = controller
        self.setWindowTitle("上下文翻译设置")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setMinimumSize(565, 480)
        self.resize(630, 530)
        body = QVBoxLayout(self)
        tabs = QTabWidget()
        body.addWidget(tabs, 1)
        tabs.addTab(self._api_tab(), "API 与模型")
        tabs.addTab(self._hotkeys_tab(), "快捷键")
        tabs.addTab(self._rules_tab(), "软件规则")
        tabs.addTab(self._general_tab(), "常规")
        footer = QHBoxLayout()
        footer.addStretch()
        close = QPushButton("关闭")
        close.clicked.connect(self.close)
        footer.addWidget(close)
        body.addLayout(footer)

    @staticmethod
    def _label(text: str = "") -> QLabel:
        label = QLabel(text)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        return label

    def _general_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        self.autostart = QCheckBox("开机自启")
        self.autostart_status = self._label()
        try:
            self.autostart.setChecked(autostart_enabled())
        except OSError:
            self.autostart.setEnabled(False)
            self.autostart_status.setText("无法读取开机自启设置。")
        self.autostart.clicked.connect(self._change_autostart)
        layout.addWidget(self.autostart)
        layout.addWidget(self.autostart_status)

        self.cache_count = self._label()
        self.refresh_cache_count()
        clear = QPushButton("清空译文缓存")
        clear.clicked.connect(self._clear_cache)
        self.cache_status = self._label()
        layout.addWidget(self.cache_count)
        layout.addWidget(clear)
        layout.addWidget(self.cache_status)
        layout.addStretch()
        return tab

    def _change_autostart(self, enabled: bool) -> None:
        try:
            set_autostart(enabled)
        except OSError:
            self.autostart.setChecked(not enabled)
            self.autostart_status.setText("无法保存开机自启设置。")
        else:
            self.autostart_status.clear()

    def refresh_cache_count(self) -> None:
        count = self.controller.cache.count()
        self.cache_count.setText(f"当前缓存条数  {count if count is not None else '暂不可用'}")

    def _clear_cache(self) -> None:
        cleared = self.controller.cache.clear()
        self.refresh_cache_count()
        self.cache_status.setText("译文缓存已清空。" if cleared else "暂时无法清空译文缓存。")

    def _api_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        settings = self.controller.settings
        self.text_fields = _EndpointFields("文本接口", settings.text)
        layout.addWidget(self.text_fields)
        self.split_vision = QCheckBox("为截图翻译使用独立视觉接口")
        self.split_vision.setChecked(settings.vision is not None)
        layout.addWidget(self.split_vision)
        self.vision_fields = _EndpointFields("视觉接口", settings.vision or Endpoint())
        self.vision_fields.setEnabled(self.split_vision.isChecked())
        self.split_vision.toggled.connect(self.vision_fields.setEnabled)
        layout.addWidget(self.vision_fields)
        layout.addWidget(self._label("密钥保存在 Windows 凭据管理器。独立视觉接口使用自己的密钥。"))
        row = QHBoxLayout()
        self.test_text = QPushButton("最小文本测试")
        self.test_image = QPushButton("小测试图验证")
        self.test_text.clicked.connect(lambda: self._test(False))
        self.test_image.clicked.connect(lambda: self._test(True))
        save = QPushButton("保存 API 设置")
        save.clicked.connect(self._save_api)
        for button in (self.test_text, self.test_image, save):
            row.addWidget(button)
        layout.addLayout(row)
        self.api_status = self._label()
        layout.addWidget(self.api_status)
        layout.addStretch()
        return tab

    def _api_values(self):
        settings = replace(self.controller.settings, text=self.text_fields.endpoint(),
                           vision=self.vision_fields.endpoint() if self.split_vision.isChecked() else None)
        keys = {"text": self.text_fields.key.text().strip(), "vision": self.vision_fields.key.text().strip()}
        return settings, keys

    def _save_api(self) -> None:
        try:
            self.controller.save_api(*self._api_values())
        except (OSError, ConfigError) as error:
            self.api_status.setText(str(error))
            return
        self.text_fields.key.clear()
        self.vision_fields.key.clear()
        self.api_status.setText("API 设置已保存。")

    def _test(self, image: bool) -> None:
        try:
            self.controller.test_api(*self._api_values(), image=image)
        except (OSError, ConfigError) as error:
            self.api_status.setText(str(error))
            return
        self.api_status.setText("正在发送测试请求…")
        self.test_text.setEnabled(False)
        self.test_image.setEnabled(False)

    def test_finished(self, message: str) -> None:
        self.api_status.setText(message)
        self.test_text.setEnabled(True)
        self.test_image.setEnabled(True)

    def _hotkeys_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        form = QFormLayout()
        self.hotkey_fields = {}
        for action, label in (("text", "划词翻译"), ("screenshot", "框选截图"), ("toggle", "切换自动划词提示")):
            edit = QLineEdit(self.controller.settings.hotkeys[action])
            form.addRow(label, edit)
            self.hotkey_fields[action] = edit
        layout.addLayout(form)
        layout.addWidget(self._label("输入 Ctrl、Alt、Shift 或 Win 与主键的组合，例如 Alt+Shift+T。"
                                     "暂停自动划词提示后，翻译快捷键仍然可用。"))
        save = QPushButton("保存快捷键")
        save.clicked.connect(self._save_hotkeys)
        layout.addWidget(save)
        self.hotkey_status = self._label()
        layout.addWidget(self.hotkey_status)
        layout.addStretch()
        return tab

    def _save_hotkeys(self) -> None:
        values = {action: edit.text().strip() for action, edit in self.hotkey_fields.items()}
        try:
            self.controller.save_hotkeys(values)
        except (OSError, ConfigError) as error:
            self.hotkey_status.setText(str(error))
            return
        self.hotkey_status.setText("快捷键已注册并保存。")

    def _rules_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.addWidget(self._label("按进程名编辑 apps.json。blacklist 关闭自动划词提示，"
                                     "allow_copy 控制模拟复制，send_window_title 显式允许发送窗口标题。"))
        self.rule_editor = QPlainTextEdit()
        self.rule_editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.rule_editor.setAccessibleName("软件规则 JSON")
        rules = {name: asdict(rule) for name, rule in self.controller.rules.items()}
        self.rule_editor.setPlainText(json.dumps(rules, ensure_ascii=False, indent=2))
        layout.addWidget(self.rule_editor, 1)
        row = QHBoxLayout()
        example = QPushButton("加入 Blender 示例")
        example.clicked.connect(self._example)
        save = QPushButton("保存软件规则")
        save.clicked.connect(self._save_rules)
        row.addWidget(example)
        row.addWidget(save)
        layout.addLayout(row)
        self.rule_status = self._label(f"配置目录  {self.controller.store.directory}")
        layout.addWidget(self.rule_status)
        return tab

    def _read_rules(self):
        try:
            return parse_rules(json.loads(self.rule_editor.toPlainText()))
        except json.JSONDecodeError as error:
            raise ConfigError(f"JSON 格式错误，位置在第 {error.lineno} 行、第 {error.colno} 列。") from None

    def _example(self) -> None:
        try:
            rules = self._read_rules()
            if "blender.exe" in rules:
                self.rule_status.setText("已有 Blender 规则。")
                return
            values = {name: asdict(rule) for name, rule in rules.items()}
            values["blender.exe"] = {"domain": "三维建模", "glossary": {"Bevel": "倒角", "Modifier": "修改器"},
                                     "blacklist": False, "send_window_title": False, "allow_copy": True}
            self.rule_editor.setPlainText(json.dumps(values, ensure_ascii=False, indent=2))
            self.rule_status.setText("已加入示例，保存后生效。")
        except ConfigError as error:
            self.rule_status.setText(str(error))

    def _save_rules(self) -> None:
        try:
            self.controller.save_rules(self._read_rules())
        except (OSError, ConfigError) as error:
            self.rule_status.setText(str(error))
            return
        self.rule_status.setText("软件规则已保存。")

    def closeEvent(self, event):
        self.closed.emit()
        super().closeEvent(event)

