@echo off
cd /d "%~dp0"
where pythonw >nul 2>nul
if not errorlevel 1 (
    start "" pythonw desktop.py
    exit /b 0
)
python desktop.py
