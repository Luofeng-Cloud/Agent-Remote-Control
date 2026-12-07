@echo off
chcp 936 >nul
cd /d "%~dp0"
title 停止 Hermes Agent 远程控制台
set "PY_EXE="
set "PYW_EXE="
if exist "%LOCALAPPDATA%\hermes\hermes-agent\.hermes-runtime\python\cpython-3.11-windows-x86_64-none\python.exe" set "PY_EXE=%LOCALAPPDATA%\hermes\hermes-agent\.hermes-runtime\python\cpython-3.11-windows-x86_64-none\python.exe"
if exist "%LOCALAPPDATA%\hermes\hermes-agent\.hermes-runtime\python\cpython-3.11-windows-x86_64-none\pythonw.exe" set "PYW_EXE=%LOCALAPPDATA%\hermes\hermes-agent\.hermes-runtime\python\cpython-3.11-windows-x86_64-none\pythonw.exe"
if not defined PY_EXE if exist "%~dp0.venv\Scripts\python.exe" set "PY_EXE=%~dp0.venv\Scripts\python.exe"
if not defined PYW_EXE if exist "%~dp0.venv\Scripts\pythonw.exe" set "PYW_EXE=%~dp0.venv\Scripts\pythonw.exe"
if not defined PY_EXE (
  for /f "delims=" %%I in ('where python 2^>nul') do (
    echo %%I | find /i "WindowsApps" >nul || if not defined PY_EXE set "PY_EXE=%%I"
  )
)
if not defined PYW_EXE (
  for /f "delims=" %%I in ('where pythonw 2^>nul') do (
    echo %%I | find /i "WindowsApps" >nul || if not defined PYW_EXE set "PYW_EXE=%%I"
  )
)
if not defined PYW_EXE set "PYW_EXE=%PY_EXE%"
if not defined PY_EXE (
  echo [错误] 未找到可用的 Python 3.10+ 环境，请先安装 Python 并加入 PATH。
  pause
  exit /b 1
)
echo 正在停止 Hermes Agent 远程控制台 与守护进程...
"%PY_EXE%" -X utf8 "%~dp0watchdog.py" --stop >nul 2>&1
"%PY_EXE%" -X utf8 "%~dp0server.py" --stop >nul 2>&1
powershell.exe -NoProfile -Command "$dir='%~dp0'.TrimEnd('\\'); Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like ('*'+$dir+'*') -and ($_.Name -match 'python') } | ForEach-Object { taskkill /F /T /PID $_.ProcessId | Out-Null }"
echo 已停止。
pause
