@echo off
setlocal
cd /d "%~dp0" || exit /b 1
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\setup_5150.ps1"
if errorlevel 1 (
  echo.
  echo Setup did not finish. Read the error above.
  if not "%FIFTYONEFIFTY_NONINTERACTIVE%"=="1" pause
  exit /b 1
)
echo.
echo Setup complete. Double-click Launch_5150.bat to open Studio.
if not "%FIFTYONEFIFTY_NONINTERACTIVE%"=="1" pause
