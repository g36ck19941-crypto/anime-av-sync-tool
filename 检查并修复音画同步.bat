@echo off
chcp 65001 >nul
setlocal
set PYTHONUTF8=1
cd /d "%~dp0"

rem ============================================================
rem  Local Anime A/V Sync Checker & Fixer Launcher
rem  1. Double-click: scan current folder or enter a path
rem  2. Drag & drop video files or folders onto this .bat file
rem ============================================================

where python >nul 2>nul
if errorlevel 1 (
    where py >nul 2>nul
    if errorlevel 1 (
        echo [ERROR] Python 3 not found in PATH. Please install Python 3.
        pause
        exit /b 1
    )
    py -3 -B "%~dp0av_sync_tool.py" --interactive %*
) else (
    python -B "%~dp0av_sync_tool.py" --interactive %*
)

echo.
pause
endlocal
