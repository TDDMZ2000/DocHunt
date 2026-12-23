@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Local Document Search

echo ============================================
echo   Local Document Search - Starting...
echo ============================================
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python not found in PATH.
    echo Please install Python 3.8+ and add it to PATH.
    pause
    exit /b 1
)

echo Starting server at http://127.0.0.1:8765
echo Browser will open automatically.
echo Press Ctrl+C to stop the server.
echo.

python app.py

echo.
echo Server stopped.
pause
