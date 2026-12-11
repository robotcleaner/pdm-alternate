@echo off
chcp 65001 >nul
title PDM Alternate Finder - Share over Internet
cd /d "%~dp0"
setlocal

echo ============================================================
echo   启动外地同事访问链路
echo ============================================================
echo.

if not exist config.json (
  echo [首次运行] 请先双击 启动.bat 生成并填写 config.json。
  echo.
  pause
  exit /b 1
)

where python >nul 2>&1
if not errorlevel 1 (
  set "PY=python"
) else (
  where py >nul 2>&1
  if errorlevel 1 goto no_python
  set "PY=py -3"
)

%PY% -c "import fastapi,uvicorn,playwright" >nul 2>&1
if errorlevel 1 (
  echo Installing dependencies, please wait ...
  %PY% -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple fastapi uvicorn playwright Pillow
  if errorlevel 1 goto pip_failed
)

echo [1/3] 检查本地查料服务 ...
%PY% server\wait_health.py --once >nul 2>&1
if errorlevel 1 goto start_service
echo       本地服务已经在运行，跳过重复启动。
goto after_service

:start_service
echo       正在新窗口启动本地服务（标题 PDM Bot）...
start "PDM Bot" cmd /k "%PY% server\pdm_bot.py"
%PY% server\wait_health.py
if errorlevel 1 goto fail_bot

:after_service
echo [2/3] 启动公网 HTTPS 隧道（窗口不要关闭）...
%PY% server\start_tunnel.py
if errorlevel 1 goto fail_tunnel

echo [3/3] 生成分享链接 ...
if not exist "tools\share_link.txt" goto fail_link
type "tools\share_link.txt"
for /f "usebackq delims=" %%u in ("tools\share_link.txt") do set "LINK=%%u"
if not defined LINK goto fail_link
start "" "%LINK%"

echo.
echo 使用期间请保持：
echo   1. 这台电脑开机、不休眠
echo   2. PDM 专用 Edge 窗口开着且已登录
echo   3. 标题为 PDM Tunnel Client 的黑色窗口不要关闭
echo.
pause
exit /b 0

:no_python
echo.
echo [ERROR] Python not found. Install Python 3.9+ and add it to PATH.
echo.
pause
exit /b 1

:pip_failed
echo.
echo [ERROR] pip install failed. Check network / proxy.
echo.
pause
exit /b 1

:fail_bot
echo.
echo [ERROR] 本地服务没有启动成功。请看标题 PDM Bot 的窗口里的报错。
echo.
pause
exit /b 1

:fail_tunnel
echo.
echo [ERROR] 隧道启动失败。请把窗口里的报错发给维护人。
echo.
pause
exit /b 1

:fail_link
echo.
echo [ERROR] 没有生成 tools\share_link.txt。
echo.
pause
exit /b 1
