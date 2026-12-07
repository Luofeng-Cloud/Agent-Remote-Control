@echo off
chcp 936 >nul
cd /d "%~dp0"
set "PYTHONPATH=%~dp0"
title Xiaomi MiMo 远程控制台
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
"%PY_EXE%" -X utf8 -c "import json,secrets,subprocess;from pathlib import Path;ep=Path('.env');txt=ep.read_text('utf-8','ignore') if ep.is_file() else '';d={};[d.__setitem__(l.split('=',1)[0].strip(),l.split('=',1)[1].strip()) for l in txt.splitlines() if l.strip() and not l.strip().startswith('#') and '=' in l];u=d.get('MIMOCODE_WEB_USER') or 'mimo';pw=d.get('MIMOCODE_WEB_PASSWORD') or '';pw=secrets.token_urlsafe(9) if (not pw or pw=='changeme') else pw;lines=txt.splitlines();def up(ls,k,v): return [f'{k}={v}' if (x.strip() and not x.strip().startswith('#') and x.split('=',1)[0].strip()==k) else x for x in ls] if any(x.strip() and not x.strip().startswith('#') and x.split('=',1)[0].strip()==k for x in ls) else ls+[f'{k}={v}'];lines=up(up(lines,'MIMOCODE_WEB_USER',u),'MIMOCODE_WEB_PASSWORD',pw);ep.write_text('\n'.join([x for x in lines if x is not None])+'\n','utf-8');print(f'USER={u}');print(f'PASS={pw}')" > "%TEMP%\_init_mimocode-web-remote.txt" 2>nul
set "SHOW_USER="
set "SHOW_PASS="
for /f "tokens=1,* delims==" %%A in ('type "%TEMP%\_init_mimocode-web-remote.txt" 2^>nul') do (
  if "%%A"=="USER" set "SHOW_USER=%%B"
  if "%%A"=="PASS" set "SHOW_PASS=%%B"
)
del /f /q "%TEMP%\_init_mimocode-web-remote.txt" >nul 2>&1
echo [1/3] 正在启动 Xiaomi MiMo 远程控制台 (127.0.0.1:9221)...
powershell.exe -NoProfile -Command "$s=([wmiclass]'Win32_ProcessStartup').CreateInstance();$s.ShowWindow=0;([wmiclass]'Win32_Process').Create('\"%PYW_EXE%\" -X utf8 \"%~dp0server.py\"','%~dp0',$s)|Out-Null"
echo [2/3] 正在确认本地守护进程 watchdog.py...
powershell.exe -NoProfile -Command "$s=([wmiclass]'Win32_ProcessStartup').CreateInstance();$s.ShowWindow=0;([wmiclass]'Win32_Process').Create('\"%PYW_EXE%\" -X utf8 \"%~dp0watchdog.py\"','%~dp0',$s)|Out-Null"
set "TS_EXE="
if exist "%ProgramFiles%\Tailscale\tailscale.exe" set "TS_EXE=%ProgramFiles%\Tailscale\tailscale.exe"
if not defined TS_EXE if exist "%ProgramFiles(x86)%\Tailscale\tailscale.exe" set "TS_EXE=%ProgramFiles(x86)%\Tailscale\tailscale.exe"
if not defined TS_EXE (
  for /f "delims=" %%I in ('where tailscale 2^>nul') do if not defined TS_EXE set "TS_EXE=%%I"
)
set "TS_HOST="
if defined TS_EXE (
  "%TS_EXE%" serve --bg --set-path /mimo http://127.0.0.1:9221
  if errorlevel 1 echo [提示] Tailscale Serve 配置未完成，请先登录 Tailscale。
  for /f "delims=" %%H in ('"%PY_EXE%" -X utf8 -c "import json,subprocess;r=subprocess.run([r'%TS_EXE%','status','--json'],capture_output=True,text=True);print(((json.loads(r.stdout).get('Self') or {}).get('DNSName') or '').rstrip('.')) if r.returncode==0 else print('')" 2^>nul') do set "TS_HOST=%%H"
) else (
  echo [提示] 未检测到 Tailscale，仅可使用本机地址访问。
)
echo.
echo ================================================================
echo   Xiaomi MiMo 远程控制台 已启动
echo   本机访问:   http://127.0.0.1:9221/mimo/
if defined TS_HOST (echo   Tailscale:  https://%TS_HOST%/mimo/) else (echo   Tailscale:  https://^<你的Tailscale节点域名^>/mimo/)
echo   登录账号:   %SHOW_USER%
echo   登录密码:   %SHOW_PASS%  (已写入 .env，可随时修改)
echo ================================================================
echo.
pause
