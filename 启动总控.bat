@echo off
chcp 936 >nul
cd /d "%~dp0"
set "PYTHONPATH=%~dp0"
title Agent Remote Control 总控台

set "PY_EXE="
for /f "delims=" %%I in ('where python 2^>nul') do (
  echo %%I | find /i "WindowsApps" >nul || if not defined PY_EXE set "PY_EXE=%%I"
)
if not defined PY_EXE (
  for /f "delims=" %%I in ('py -3 -c "import sys; print(sys.executable)" 2^>nul') do (
    echo %%I | find /i "WindowsApps" >nul || if not defined PY_EXE set "PY_EXE=%%I"
  )
)
if not defined PY_EXE (
  echo [错误] 未找到可用的 Python 解释器（请安装 Python 3.10+）。
  pause
  exit /b 1
)

:menu
cls
echo ================================================================
echo         Agent Remote Control 统一总控台
echo ================================================================
echo.
"%PY_EXE%" -X utf8 "%~dp0ctl.py" status
echo.
echo  [1] 启动网关 (start)
echo  [2] 停止网关 (stop)
echo  [3] 重启网关 (restart)
echo  [4] 查看详细状态 (status)
echo  [5] 打开本地控制台
echo  [D] 环境自检 (doctor)
echo  [O] 一键向导部署 (onboard --agents auto)
echo  [C] 查看登录账号与远程链接 (credentials)
echo  [T] 修复 Tailscale Serve 映射 (repair-tailscale)
echo  [0] 退出
echo.
set "CHOICE="
set /p "CHOICE=请选择操作编号 [0-5 / D / O / C / T]: "
if "%CHOICE%"=="1" goto do_start
if "%CHOICE%"=="2" goto do_stop
if "%CHOICE%"=="3" goto do_restart
if "%CHOICE%"=="4" goto do_status
if "%CHOICE%"=="5" goto do_open
if /i "%CHOICE%"=="D" goto do_doctor
if /i "%CHOICE%"=="O" goto do_onboard
if /i "%CHOICE%"=="C" goto do_credentials
if /i "%CHOICE%"=="T" goto do_repair_ts
if "%CHOICE%"=="0" exit /b 0
goto menu

:do_start
echo.
"%PY_EXE%" -X utf8 "%~dp0ctl.py" start
pause
goto menu

:do_stop
echo.
"%PY_EXE%" -X utf8 "%~dp0ctl.py" stop
pause
goto menu

:do_restart
echo.
"%PY_EXE%" -X utf8 "%~dp0ctl.py" restart
pause
goto menu

:do_status
echo.
"%PY_EXE%" -X utf8 "%~dp0ctl.py" status
pause
goto menu

:do_open
echo.
"%PY_EXE%" -X utf8 -c "import webbrowser, ctl; u=f'http://127.0.0.1:{ctl._port()}/'; print('Opening', u); webbrowser.open(u)"
pause
goto menu

:do_doctor
echo.
"%PY_EXE%" -X utf8 "%~dp0ctl.py" doctor
pause
goto menu

:do_onboard
echo.
"%PY_EXE%" -X utf8 "%~dp0ctl.py" onboard --agents auto
pause
goto menu

:do_credentials
echo.
"%PY_EXE%" -X utf8 "%~dp0ctl.py" credentials
pause
goto menu

:do_repair_ts
echo.
"%PY_EXE%" -X utf8 "%~dp0ctl.py" repair-tailscale
pause
goto menu
