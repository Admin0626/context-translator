$ErrorActionPreference = 'Stop'
Push-Location -LiteralPath $PSScriptRoot
try {
    $python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
        throw 'Create .venv and install requirements.txt and PyInstaller first.'
    }

    $buildDir = Join-Path $PSScriptRoot 'build'
    New-Item -ItemType Directory -Path $buildDir -Force | Out-Null
    $icon = Join-Path $buildDir 'ContextTranslator.ico'
    @'
from pathlib import Path
import struct
import sys

from PySide6.QtCore import QByteArray, QBuffer, QIODevice
from PySide6.QtWidgets import QApplication
from ui_popup import tray_icon

app = QApplication(["build-icon", "-platform", "offscreen"])
pixmap = tray_icon().pixmap(48, 48)
data = QByteArray()
buffer = QBuffer(data)
buffer.open(QIODevice.OpenModeFlag.WriteOnly)
if not pixmap.save(buffer, "PNG"):
    raise RuntimeError("Failed to create the application icon.")
png = bytes(data)
header = struct.pack("<HHH", 0, 1, 1)
entry = struct.pack("<BBBBHHII", pixmap.width(), pixmap.height(), 0, 0, 1, 32, len(png), 22)
Path(sys.argv[1]).write_bytes(header + entry + png)
'@ | & $python -B - $icon
    if ($LASTEXITCODE -ne 0) { throw 'Icon generation failed.' }

    & $python -B -m PyInstaller --noconfirm --windowed --onedir --noupx `
        --name ContextTranslator --icon $icon --specpath $buildDir `
        --hidden-import pynput.keyboard._win32 --hidden-import pynput.mouse._win32 `
        main.py
    if ($LASTEXITCODE -ne 0) { throw 'PyInstaller failed.' }

    $exe = Join-Path $PSScriptRoot 'dist\ContextTranslator\ContextTranslator.exe'
    if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) {
        throw 'The packaged executable is missing.'
    }
    @'
from shutil import make_archive

make_archive("dist/ContextTranslator-win64", "zip", "dist", "ContextTranslator")
'@ | & $python -B -
    if ($LASTEXITCODE -ne 0) { throw 'ZIP creation failed.' }
    Write-Host 'Built dist\ContextTranslator\ContextTranslator.exe and dist\ContextTranslator-win64.zip'
} finally {
    Pop-Location
}
