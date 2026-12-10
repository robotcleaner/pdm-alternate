@echo off
chcp 65001 >nul
title Open firewall ports for PDM Bot
net session >nul 2>&1
if errorlevel 1 (
  echo [ERROR] Administrator rights required.
  echo         Right-click this file - "Run as administrator".
  echo.
  pause
  exit /b 1
)

echo Opening ports 8848-8859 for LAN access ...
for /L %%P in (8848,1,8859) do (
  netsh advfirewall firewall delete rule name="PDM Bot %%P" >nul 2>&1
  netsh advfirewall firewall add rule name="PDM Bot %%P" dir=in action=allow protocol=TCP localport=%%P >nul
)

echo.
echo [OK] Done. Colleagues can now open the address shown in the bot console.
echo.
pause
