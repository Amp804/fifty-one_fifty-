@echo off
setlocal
cd /d "%~dp0.." || exit /b 1
set "PYTHONPATH=%CD%\src"
set "LIBRARY_MANAGER_SKIP_PRODUCTION_PROBE=1"
set "PYTHON=G:\Programs\fifty_one_fifty\venvs\core\Scripts\python.exe"
if not exist "%PYTHON%" (
  echo Studio Python environment is missing at "%PYTHON%".
  pause
  exit /b 1
)
"%PYTHON%" -B -m tools.launch_studio_workspace %*
if errorlevel 1 (
  echo Studio exited with an error. Review the message above.
  pause
  exit /b 1
)
