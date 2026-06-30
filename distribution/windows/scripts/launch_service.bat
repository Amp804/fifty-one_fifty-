@echo off
setlocal
set "ROOT=%~dp0.."
set "EXE=%ROOT%\bin\fifty-one-fifty-service.exe"
if not exist "%EXE%" (
  echo Missing service executable: "%EXE%"
  exit /b 1
)
"%EXE%" %*
