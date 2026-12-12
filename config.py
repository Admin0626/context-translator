"""Local preferences, application rules, and Windows Credential Manager."""
from __future__ import annotations

import ctypes as ct
from ctypes import wintypes as wt
from dataclasses import asdict, dataclass, field
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from urllib.parse import urlsplit, urlunsplit
import winreg


DEFAULT_HOTKEYS = {"text": "Alt+T", "screenshot": "Alt+Q", "toggle": "Alt+Shift+T"}
AUTOSTART_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_NAME = "ContextTranslator"
MANUAL_COPY_APPS = frozenset({
    "windowsterminal.exe", "windowsterminalpreview.exe", "cmd.exe", "conhost.exe",
    "openconsole.exe", "powershell.exe", "powershell_ise.exe", "pwsh.exe",
    "mintty.exe", "wezterm-gui.exe", "alacritty.exe", "putty.exe", "kitty.exe",
    "mstsc.exe", "msrdc.exe", "msrdcw.exe", "rdclient.windows.exe", "wfica32.exe",
})


class ConfigError(ValueError):
    pass


def startup_command() -> str:
    executable = Path(sys.executable)
    if getattr(sys, "frozen", False):
        return f'"{executable}"'
    script = Path(__file__).resolve().with_name("main.py")
    return f'"{executable.with_name("pythonw.exe")}" "{script}"'


def autostart_enabled() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY) as key:
            value, _ = winreg.QueryValueEx(key, AUTOSTART_NAME)
            return bool(value)
    except FileNotFoundError:
        return False


def set_autostart(enabled: bool) -> None:
    if enabled:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, AUTOSTART_NAME, 0, winreg.REG_SZ, startup_command())
    else:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, AUTOSTART_NAME)
        except FileNotFoundError:
            pass


def process_key(value: str) -> str:
    return value.replace("/", "\\").rsplit("\\", 1)[-1].strip().casefold()


@dataclass(frozen=True)
class AppRule:
    domain: str = ""
    glossary: dict[str, str] = field(default_factory=dict)
    blacklist: bool = False
    send_window_title: bool = False
    allow_copy: bool = True


def match_rule(rules: dict[str, AppRule], process: str) -> AppRule:
    return rules.get(process_key(process), AppRule())


def _object(value: object, label: str) -> dict:
    if not isinstance(value, dict):
        raise ConfigError(f"{label}应为 JSON 对象。")
    return value


def _string(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise ConfigError(f"{label}应为文本。")
    return value.strip()


def parse_rules(data: object) -> dict[str, AppRule]:
    rules = {}
    for process, values in _object(data, "软件规则").items():
        name = process_key(_string(process, "进程名"))
        if not name or name in rules:
            raise ConfigError("软件规则包含空白或重复的进程名。")
        fields = _object(values, name)
        unknown = fields.keys() - {"domain", "glossary", "blacklist", "send_window_title", "allow_copy"}
        if unknown:
            raise ConfigError(f"{name} 包含未知字段 {', '.join(sorted(unknown))}。")
        flags = {}
        for key, default in (("blacklist", False), ("send_window_title", False), ("allow_copy", True)):
            flags[key] = fields.get(key, default)
            if not isinstance(flags[key], bool):
                raise ConfigError(f"{name} 的 {key} 应为布尔值。")
        glossary = {}
        for source, target in _object(fields.get("glossary", {}), f"{name} 的术语表").items():
            source = _string(source, "原术语")
            target = _string(target, "术语译名")
            if not source or not target or source in glossary:
                raise ConfigError(f"{name} 的术语表包含空白或重复术语。")
            glossary[source] = target
        rules[name] = AppRule(_string(fields.get("domain", ""), "领域"), glossary, **flags)
    return rules


def chat_url(base_url: str) -> str:
    try:
        parts = urlsplit(base_url.strip())
        parts.port  # Validate explicit ports.
    except ValueError:
        raise ConfigError("接口地址无效。") from None
    if (parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None
            or parts.query or parts.fragment or any(char.isspace() for char in base_url.strip())):
        raise ConfigError("请输入有效的 HTTP(S) 接口地址。地址中不能包含账号、查询参数或片段。")
    path = parts.path.rstrip("/")
    if not path.endswith("/chat/completions"):
        path += "/chat/completions"
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, "", ""))


@dataclass(frozen=True)
class Endpoint:
    base_url: str = "https://api.openai.com/v1"
    model: str = ""


@dataclass(frozen=True)
class Settings:
    text: Endpoint = field(default_factory=Endpoint)
    vision: Endpoint | None = None
    hotkeys: dict[str, str] = field(default_factory=lambda: DEFAULT_HOTKEYS.copy())
    selection_enabled: bool = True

    def profile(self, vision: bool) -> tuple[str, Endpoint]:
        if vision and self.vision is not None:
            return "vision", self.vision
        return "text", self.text


def _endpoint(data: object) -> Endpoint:
    fields = _object(data, "接口配置")
    endpoint = Endpoint(_string(fields.get("base_url", Endpoint().base_url), "接口地址"),
                        _string(fields.get("model", ""), "模型名"))
    chat_url(endpoint.base_url)
    return endpoint


def parse_settings(data: object) -> Settings:
    fields = _object(data, "程序设置")
    hotkeys = _object(fields.get("hotkeys", {}), "快捷键")
    enabled = fields.get("selection_enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError("selection_enabled 应为布尔值。")
    return Settings(
        text=_endpoint(fields.get("text", {})),
        vision=_endpoint(fields["vision"]) if fields.get("vision") is not None else None,
        hotkeys={key: _string(hotkeys.get(key, default), key) for key, default in DEFAULT_HOTKEYS.items()},
        selection_enabled=enabled,
    )


def cred_target(kind: str, endpoint: Endpoint) -> str:
    fingerprint = hashlib.sha256(chat_url(endpoint.base_url).encode()).hexdigest()
    return f"context-translator/{kind}/{fingerprint}"


class _Credential(ct.Structure):
    _fields_ = [
        ("Flags", wt.DWORD), ("Type", wt.DWORD), ("TargetName", wt.LPWSTR),
        ("Comment", wt.LPWSTR), ("LastWritten", wt.FILETIME),
        ("CredentialBlobSize", wt.DWORD), ("CredentialBlob", ct.POINTER(ct.c_ubyte)),
        ("Persist", wt.DWORD), ("AttributeCount", wt.DWORD), ("Attributes", ct.c_void_p),
        ("TargetAlias", wt.LPWSTR), ("UserName", wt.LPWSTR),
    ]


class WindowsCredentials:
    def __init__(self) -> None:
        advapi = ct.WinDLL("advapi32", use_last_error=True)
        pointer = ct.POINTER(_Credential)
        self._read = advapi.CredReadW
        self._read.argtypes = (wt.LPCWSTR, wt.DWORD, wt.DWORD, ct.POINTER(pointer))
        self._write = advapi.CredWriteW
        self._write.argtypes = (pointer, wt.DWORD)
        self._delete = advapi.CredDeleteW
        self._delete.argtypes = (wt.LPCWSTR, wt.DWORD, wt.DWORD)
        self._free = advapi.CredFree
        self._free.argtypes = (ct.c_void_p,)
        self._free.restype = None

    def read(self, target: str) -> str | None:
        data = ct.POINTER(_Credential)()
        if not self._read(target, 1, 0, ct.byref(data)):
            error = ct.get_last_error()
            if error == 1168:  # ERROR_NOT_FOUND
                return None
            raise ct.WinError(error)
        try:
            return ct.string_at(data.contents.CredentialBlob, data.contents.CredentialBlobSize).decode("utf-8")
        finally:
            self._free(data)

    def write(self, target: str, key: str | None) -> None:
        if key is None:
            if not self._delete(target, 1, 0) and ct.get_last_error() != 1168:
                raise ct.WinError(ct.get_last_error())
            return
        blob = key.encode("utf-8")
        if not blob or len(blob) > 2560 or any(char.isspace() for char in key):
            raise ConfigError("API 密钥须为单行非空文本，且不超过 2560 字节。")
        buffer = (ct.c_ubyte * len(blob)).from_buffer_copy(blob)
        credential = _Credential(Type=1, TargetName=target, CredentialBlobSize=len(blob),
                                 CredentialBlob=buffer, Persist=2, UserName="context-translator")
        if not self._write(ct.byref(credential), 0):
            raise ct.WinError(ct.get_last_error())


class ConfigStore:
    def __init__(self, directory: Path | None = None, credentials=None) -> None:
        self.directory = directory if directory is not None else Path(os.environ["LOCALAPPDATA"]) / "context-translator"
        self._credentials = credentials

    @property
    def credentials(self):
        if self._credentials is None:
            self._credentials = WindowsCredentials()
        return self._credentials

    def _read(self, filename: str) -> object:
        path = self.directory / filename
        try:
            return json.loads(path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            return {}
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise ConfigError(f"无法读取 {filename}（{error}）。") from error

    def _write(self, filename: str, data: dict) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.directory,
                                         suffix=".tmp", delete=False) as output:
            temporary = Path(output.name)
            try:
                json.dump(data, output, ensure_ascii=False, indent=2)
                output.write("\n")
                output.close()
                temporary.replace(self.directory / filename)
            finally:
                output.close()
                temporary.unlink(missing_ok=True)

    def load(self) -> Settings:
        return parse_settings(self._read("config.json"))

    def load_rules(self) -> dict[str, AppRule]:
        return parse_rules(self._read("apps.json"))

    def save(self, settings: Settings) -> None:
        self._write("config.json", asdict(settings))

    def save_rules(self, rules: dict[str, AppRule]) -> None:
        self._write("apps.json", {name: asdict(rule) for name, rule in rules.items()})

    def resolve(self, settings: Settings, vision: bool, new_keys: dict[str, str] | None = None) -> tuple[Endpoint, str]:
        kind, endpoint = settings.profile(vision)
        chat_url(endpoint.base_url)
        if not endpoint.model:
            raise ConfigError("请填写视觉模型名称。" if vision else "请填写文本模型名称。")
        key = (new_keys or {}).get(kind) or self.credentials.read(cred_target(kind, endpoint))
        if not key:
            raise ConfigError("请为独立视觉接口配置密钥。" if kind == "vision" else "请配置文本接口密钥。")
        if len(key.encode("utf-8")) > 2560 or any(char.isspace() for char in key):
            raise ConfigError("API 密钥须为单行非空文本，且不超过 2560 字节。")
        return endpoint, key

    def save_api(self, settings: Settings, new_keys: dict[str, str]) -> None:
        self.resolve(settings, False, new_keys)
        profiles = {"text": settings.text}
        if settings.vision is not None:
            self.resolve(settings, True, new_keys)
            profiles["vision"] = settings.vision
        previous = {}
        try:
            for kind, endpoint in profiles.items():
                if key := new_keys.get(kind):
                    target = cred_target(kind, endpoint)
                    previous[target] = self.credentials.read(target)
                    self.credentials.write(target, key)
            self.save(settings)
        except (OSError, ValueError):
            for target, key in previous.items():
                self.credentials.write(target, key)
            raise

