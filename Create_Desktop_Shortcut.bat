@echo off
setlocal
cd /d "%~dp0" || exit /b 1
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\create_desktop_shortcut.ps1"
if errorlevel 1 (
  echo.
  echo Shortcut creation failed. Read the error above.
  if not "%FIFTYONEFIFTY_NONINTERACTIVE%"=="1" pause
  exit /b 1
)
echo Shortcut setup finished. See the created shortcuts above.
if not "%FIFTYONEFIFTY_NONINTERACTIVE%"=="1" pause
