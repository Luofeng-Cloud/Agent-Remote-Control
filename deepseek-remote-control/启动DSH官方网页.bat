@echo off
chcp 936 >nul
setlocal
cd /d "%~dp0"
set "PYTHONPATH=%~dp0"
title DeepSeek Harness 官方网页 - 启动

set "PY_EXE="
if exist "%LOCALAPPDATA%\hermes\hermes-agent\.hermes-runtime\python\cpython-3.11-windows-x86_64-none\python.exe" set "PY_EXE=%LOCALAPPDATA%\hermes\hermes-agent\.hermes-runtime\python\cpython-3.11-windows-x86_64-none\python.exe"
if not defined PY_EXE if exist "%LOCALAPPDATA%\hermes\hermes-agent\venv\Scripts\python.exe" set "PY_EXE=%LOCALAPPDATA%\hermes\hermes-agent\venv\Scripts\python.exe"
if not defined PY_EXE (
    for /f "delims=" %%I in ('where python 2^>nul') do (
        echo %%I | find /i "WindowsApps" >nul || if not defined PY_EXE set "PY_EXE=%%I"
    )
)
if not defined PY_EXE (
    echo [错误] 未找到可用的 Python 解释器。
    pause
    exit /b 1
)

set "SUITE_CTL=%~dp0..\suite_ctl.py"
if not exist "%SUITE_CTL%" (
    echo [错误] 未找到上级目录总控脚本 suite_ctl.py。
    pause
    exit /b 1
)

echo 正在通过总控启动 DeepSeek Harness 官方网页 (dsh)...
"%PY_EXE%" -X utf8 "%SUITE_CTL%" start dsh
set "RC=%errorlevel%"
echo.
echo 说明: 完整认证链接保存在 dsh-url.txt，或通过总控查看。
echo.
if not "%RC%"=="0" (
    echo [提示] 启动返回异常状态码 %RC%，请查看日志排查。
    pause
    exit /b %RC%
)
timeout /t 3 >nul 2>&1 || ping -n 4 127.0.0.1 >nul
exit /b 0
