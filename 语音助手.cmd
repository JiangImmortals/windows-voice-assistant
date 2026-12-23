@echo off
cd /d "%~dp0"
if not exist ".desktop-venv\Scripts\pythonw.exe" (
    echo Run scripts\setup.ps1 first.
    pause
    exit /b 1
)
start "" ".desktop-venv\Scripts\pythonw.exe" -X utf8 -m desktop.app_window
