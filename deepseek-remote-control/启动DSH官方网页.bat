@echo off
chcp 936 >nul
cd /d "%~dp0"
set "PYTHONPATH=%~dp0"
title DeepSeek Harness 官方网页端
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
if not exist "%~dp0.env" if exist "%~dp0.env.example" copy /y "%~dp0.env.example" "%~dp0.env" >nul
if not exist "%~dp0node_modules" (
  echo [0/3] 首次运行检测到缺少本地 node_modules，正在安装 @deepseek-ai/dsh 依赖...
  call npm install --no-audit --no-fund
  if errorlevel 1 (
    echo [错误] npm install 失败，请先安装 Node.js ^(>=20^) 后重试。
    pause
    exit /b 1
  )
)
set "EFF_PORT="
for /f "delims=" %%P in ('"%PY_EXE%" -X utf8 "%~dp0runner.py" --print-port') do set "EFF_PORT=%%P"
if not defined EFF_PORT set "EFF_PORT=3080"
echo [1/3] 正在启动 DeepSeek Harness 官方网页端 (127.0.0.1:%EFF_PORT%)...
"%PY_EXE%" -X utf8 "%~dp0runner.py" --start
if errorlevel 1 (
  echo [错误] 服务启动失败，请查看当前目录日志文件。
  pause
  exit /b 1
)
echo [2/3] 正在启动守护进程 watchdog.py...
powershell.exe -NoProfile -Command "$s=([wmiclass]'Win32_ProcessStartup').CreateInstance();$s.ShowWindow=0;([wmiclass]'Win32_Process').Create('\"%PYW_EXE%\" -X utf8 \"%~dp0watchdog.py\"','%~dp0',$s)|Out-Null"
set "TS_EXE="
if exist "%ProgramFiles%\Tailscale\tailscale.exe" set "TS_EXE=%ProgramFiles%\Tailscale\tailscale.exe"
if not defined TS_EXE if exist "%ProgramFiles(x86)%\Tailscale\tailscale.exe" set "TS_EXE=%ProgramFiles(x86)%\Tailscale\tailscale.exe"
if not defined TS_EXE (
  for /f "delims=" %%I in ('where tailscale 2^>nul') do if not defined TS_EXE set "TS_EXE=%%I"
)
if defined TS_EXE (
  "%TS_EXE%" serve --bg --set-path /dsh http://127.0.0.1:%EFF_PORT%
  if errorlevel 1 echo [提示] Tailscale Serve 配置未完成，请先登录 Tailscale。
) else (
  echo [提示] 未检测到 Tailscale，仅可使用本机地址访问。
)
echo.
if exist "%~dp0dsh-url.txt" (
  echo [3/3] 访问地址 (请复制整行含 Token 打开):
  type "%~dp0dsh-url.txt"
) else (
  echo [提示] 本地访问地址: http://127.0.0.1:%EFF_PORT%/
)
echo.
pause
