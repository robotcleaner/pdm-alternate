@echo off
chcp 65001 >nul
title PDM Alternate Finder - Bot
cd /d "%~dp0"

if not exist config.json (
  echo [首次运行] 正在从 config.example.json 创建 config.json
  copy /Y config.example.json config.json >nul 2>&1
  echo 请用记事本打开 config.json，填写 pdm_user / pdm_pass 后再运行本脚本。
  echo 配置文件只在本地使用，请勿提交到 GitHub。
  pause
  exit /b 1
)

echo ============================================================
echo   PDM Alternate Finder - starting local bot
echo ============================================================
echo.

where python >nul 2>&1
if errorlevel 1 (
  echo [ERROR] Python not found.
  echo         Install Python 3.9+ and check "Add python.exe to PATH".
  echo.
  pause
  exit /b 1
)

python -c "import fastapi,uvicorn,playwright" >nul 2>&1
if errorlevel 1 (
  echo Installing dependencies, please wait ...
  python -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple fastapi uvicorn playwright
  if errorlevel 1 (
    echo.
    echo [ERROR] pip install failed. Check network / proxy.
    pause
    exit /b 1
  )
)

echo Starting service. A dedicated Edge window will open.
echo Log in to PDM in that window once, then leave it running.
echo.
python server\pdm_bot.py

echo.
echo Service stopped.
pause
