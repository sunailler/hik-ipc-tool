@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Hikvision IPC Tool

py -3 -c "import sys" >nul 2>nul
if not errorlevel 1 (
    py -3 hik_ipc_tool.py %*
    goto end
)
python -c "import sys" >nul 2>nul
if not errorlevel 1 (
    python hik_ipc_tool.py %*
    goto end
)
echo.
echo Python 3 not found.
echo Install Python 3.8+ from python.org, tick "Add python.exe to PATH", then run again.
echo.
pause
:end
