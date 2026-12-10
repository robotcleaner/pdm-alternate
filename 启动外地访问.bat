@echo off
chcp 65001 >nul
title PDM Alternate Finder - Share over Internet
cd /d "%~dp0"

echo ============================================================
echo   启动外地同事访问链路
echo ============================================================
echo.
echo [1/2] 启动本地查料服务（已启动则会自动跳过）
start "PDM Bot" /min cmd /c "python server\pdm_bot.py"
timeout /t 10 >nul

echo [2/2] 启动公网 HTTPS 隧道
python server\start_tunnel.py
if errorlevel 1 goto fail

echo.
echo 完整分享链接（含访问口令）：
if exist "tools\share_link.txt" (
  type "tools\share_link.txt"
  for /f "usebackq delims=" %%u in ("tools\share_link.txt") do set "LINK=%%u"
)
if defined LINK start "" "%LINK%"

echo.
echo 使用期间请保持：
echo   1. 这台电脑开机、不休眠
echo   2. PDM 专用 Edge 窗口开着且已登录
echo   3. 隧道窗口不要关闭
echo.
pause
exit /b 0

:fail
echo.
echo [ERROR] 隧道启动失败，请查看 tools\localhost-run.log
echo.
pause
exit /b 1
