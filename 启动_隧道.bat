@echo off
title PDM Tunnel (SSH)
cd /d "%~dp0"
echo ============================================================
echo   PDM Tunnel Client - keep this window OPEN
echo   请先确保本地服务已启动（双击 启动.bat，PDM 已登录）
echo ============================================================
echo.
echo Fixing key file permissions...
icacls tunnel_key /inheritance:r /grant:r "%USERNAME%:R" >nul 2>&1
echo Checking ssh...
ssh -V 2>&1
echo.
echo 完整分享链接（含访问口令）：
where python >nul 2>&1
if not errorlevel 1 (
  python server\start_tunnel.py --link
) else (
  where py >nul 2>&1
  if not errorlevel 1 py -3 server\start_tunnel.py --link
)
if exist "tools\share_link.txt" (
  type "tools\share_link.txt"
) else (
  echo [提示] 未能生成 share_link.txt，可用下面的基础地址加 ?key=口令 访问。
  echo https://47.77.229.61.nip.io/
)
echo.
echo Connecting tunnel... (this window must stay open)
ssh -N -R 0.0.0.0:8848:127.0.0.1:8848 -i tunnel_key -o StrictHostKeyChecking=no -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -o ExitOnForwardFailure=yes root@47.77.229.61
echo.
echo [Tunnel stopped] ssh exit code = %errorlevel%
echo If this window closes by itself, tell the assistant the code above.
pause
