@echo off
chcp 936 >nul
cd /d "%~dp0"
set "PYTHONPATH=%~dp0"
title Agent Remote Control 总控中心 (6 合 1)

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

:menu
cls
echo ================================================================
echo       Agent Remote Control 总控中心 (Tailscale 6 合 1)
echo ================================================================
echo.
"%PY_EXE%" -X utf8 "%~dp0suite_ctl.py" status
echo.
echo  [1] 一键全部启动 / 恢复异常服务与总守护
echo  [2] 一键全部停止（含总守护与各子服务）
echo  [3] 一键全部重启（并行重启全部服务）
echo  [4] 启动 / 恢复指定单个服务 (hermes/mimo/claude/codex/dsh/kimi)
echo  [5] 暂停指定单个服务（标记 PAUSED，看门狗不自动拉起）
echo  [6] 重启指定单个服务 (hermes/mimo/claude/codex/dsh/kimi)
echo  [7] 显示完整访问网址（含 DSH / Kimi 认证参数）
echo  [8] 修复 Tailscale Serve 映射路由
echo  [9] 重新注册开机登录后 15 秒自启任务
echo  [O] 在默认浏览器一键打开全套本机入口 (含 DSH/Kimi 令牌直登)
echo  [0] 退出
echo.
set "CHOICE="
set /p "CHOICE=请选择操作编号 [0-9 / O]: "
if "%CHOICE%"=="1" goto do_start
if "%CHOICE%"=="2" goto do_stop
if "%CHOICE%"=="3" goto do_restart_all
if "%CHOICE%"=="4" goto do_start_one
if "%CHOICE%"=="5" goto do_stop_one
if "%CHOICE%"=="6" goto do_restart_one
if "%CHOICE%"=="7" goto do_tokens
if "%CHOICE%"=="8" goto do_repair_ts
if "%CHOICE%"=="9" goto do_autostart
if /i "%CHOICE%"=="O" goto do_open_local
if "%CHOICE%"=="0" exit /b 0
goto menu

:do_start
echo.
"%PY_EXE%" -X utf8 "%~dp0suite_ctl.py" start all
pause
goto menu

:do_stop
echo.
"%PY_EXE%" -X utf8 "%~dp0suite_ctl.py" stop all
pause
goto menu

:do_restart_all
echo.
"%PY_EXE%" -X utf8 "%~dp0suite_ctl.py" restart all
pause
goto menu

:do_start_one
echo.
set "SVC="
set /p "SVC=请输入要启动/恢复的服务名 (hermes / mimo / claude / codex / dsh / kimi): "
if not defined SVC goto menu
"%PY_EXE%" -X utf8 "%~dp0suite_ctl.py" start "%SVC%"
pause
goto menu

:do_stop_one
echo.
set "SVC="
set /p "SVC=请输入要暂停的服务名 (hermes / mimo / claude / codex / dsh / kimi): "
if not defined SVC goto menu
"%PY_EXE%" -X utf8 "%~dp0suite_ctl.py" stop "%SVC%"
pause
goto menu

:do_restart_one
echo.
set "SVC="
set /p "SVC=请输入要重启的服务名 (hermes / mimo / claude / codex / dsh / kimi): "
if not defined SVC goto menu
"%PY_EXE%" -X utf8 "%~dp0suite_ctl.py" restart "%SVC%"
pause
goto menu

:do_tokens
echo.
"%PY_EXE%" -X utf8 "%~dp0suite_ctl.py" status --show-tokens
pause
goto menu

:do_repair_ts
echo.
"%PY_EXE%" -X utf8 "%~dp0suite_ctl.py" repair-tailscale
pause
goto menu

:do_autostart
echo.
"%PY_EXE%" -X utf8 "%~dp0suite_ctl.py" install-autostart
pause
goto menu

:do_open_local
echo.
"%PY_EXE%" -X utf8 "%~dp0suite_ctl.py" open-local
pause
goto menu
