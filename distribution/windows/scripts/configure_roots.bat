@echo off
setlocal
set "ROOT=%~dp0.."
set "EXE=%ROOT%\bin\fifty-one-fifty-root-config.exe"
if not exist "%EXE%" (
  echo Missing configuration utility: "%EXE%"
  exit /b 1
)
if "%~1"=="" (
  "%EXE%" gui
) else (
  "%EXE%" %*
)
