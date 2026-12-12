# Context Translator

Context Translator 是一个驻留在 Windows 系统托盘的翻译工具。它能翻译选中的文字或框选的截图，并参考来源软件和自定义术语表。结果卡片支持复制、固定、重新翻译和查看译法说明。

## 安装与启动

下载 Windows x64 便携包 `ContextTranslator-win64.zip`，解压整个压缩包，双击 `ContextTranslator\ContextTranslator.exe`。无需安装 Python。请将 EXE 和同目录的 `_internal` 文件夹一起保留。

首次运行后，从系统托盘的「译」图标打开「设置」，填写 API 接口、模型和密钥。重复启动时，程序会提示已有实例运行。

在「设置 → 常规」勾选「开机自启」后，程序会在当前 Windows 用户登录时启动，无需管理员权限。如果移动了程序目录，可从新位置打开程序，取消勾选再重新勾选以更新启动路径。

### 从源码运行

在 Windows 的项目目录打开 PowerShell，使用 Python 3.14 创建虚拟环境。

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe main.py --settings
```

`--settings` 会在启动时打开设置。日常使用可省略该参数，从系统托盘的「译」图标进入设置或退出。

### 自行打包

完成上面的虚拟环境和依赖安装后，在 Windows x64 上执行以下命令。

```powershell
.\.venv\Scripts\python.exe -m pip install "pyinstaller>=6.17,<7"
.\build.ps1
```

脚本生成 `dist\ContextTranslator\ContextTranslator.exe` 和可直接分发的 `dist\ContextTranslator-win64.zip`。

## 使用方式

| 操作 | 用法 |
| --- | --- |
| 划词翻译 | 选中文字后，点击鼠标旁的「译」按钮 |
| `Alt+T` | 翻译当前选区。取不到文字时打开快捷输入框 |
| `Alt+Q` | 冻结多屏画面并框选要翻译的区域。按 `Esc` 取消 |
| `Alt+Shift+T` | 启用或暂停自动划词提示，翻译快捷键仍可使用 |

可在「设置 → 快捷键」修改组合键。截图翻译也可以从托盘菜单打开。

## API 与本地配置

在「设置 → API 与模型」填写接口地址、模型名和 API 密钥，点击「保存 API 设置」。服务需要兼容 OpenAI Chat Completions 的流式响应。截图翻译需要支持图像输入的模型，可共用文本接口，也可配置独立的视觉接口和密钥。

应用会把待译文字或框选的图像发送给所配置的服务，窗口标题默认留在本地。接口地址、模型和快捷键保存在 `%LOCALAPPDATA%\context-translator\config.json`。API 密钥由 Windows 凭据管理器的「Windows 凭据 → 普通凭据」保管，条目名以 `context-translator/` 开头。

## 本地译文缓存

成功完成的非空文本译文会保存到 `%LOCALAPPDATA%\context-translator\cache.sqlite3`。相同原文在同一软件、API 地址、模型和术语规则下可直接显示已保存的译文，无需再次请求接口。允许发送窗口标题的软件也按窗口标题区分缓存。

「重新翻译」会请求接口，成功后覆盖对应译文。截图翻译和译法说明每次都请求接口。缓存最多保留 2000 条，优先淘汰最久未使用的条目。可在「设置 → 常规」查看当前缓存条数或清空译文缓存。

## 软件规则

在「设置 → 软件规则」添加按进程名匹配的 JSON 规则并保存。配置写入 `%LOCALAPPDATA%\context-translator\apps.json`。

```json
{
  "blender.exe": {
    "domain": "三维建模",
    "glossary": { "Bevel": "倒角" },
    "blacklist": false,
    "allow_copy": true,
    "send_window_title": false
  }
}
```

- `domain` 和 `glossary` 为指定软件提供领域和术语译名。
- `blacklist: true` 关闭该软件的自动划词提示。
- `allow_copy: false` 禁用该软件通过模拟 `Ctrl+C` 取词的后备方式。
- `send_window_title: true` 允许把该软件的窗口标题随翻译请求发送。

## 运行测试

```powershell
.\.venv\Scripts\python.exe -B -m unittest discover -s tests -v
```
