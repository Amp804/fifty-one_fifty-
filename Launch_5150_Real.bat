@echo off
setlocal
cd /d "%~dp0" || exit /b 1
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\launch_owner_studio.ps1" %*
if errorlevel 1 (
  echo.
  echo Studio did not start. Read the error above.
  if not "%FIFTYONEFIFTY_NONINTERACTIVE%"=="1" pause
  exit /b 1
)
