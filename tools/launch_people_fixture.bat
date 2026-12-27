@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0launch_people_fixture.ps1" %*
if errorlevel 1 (
  echo.
  echo The fixture did not start. Read the error above and press any key to close.
  pause >nul
)
