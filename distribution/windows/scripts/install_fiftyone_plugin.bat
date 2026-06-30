@echo off
setlocal
set "ROOT=%~dp0.."
set "PLUGIN_SRC=%ROOT%\fiftyone_plugins\library_manager_readonly"
if "%FIFTYONE_PLUGIN_DIR%"=="" (
  set "PLUGIN_DST=%USERPROFILE%\fiftyone\__plugins__\library_manager_readonly"
) else (
  set "PLUGIN_DST=%FIFTYONE_PLUGIN_DIR%\library_manager_readonly"
)
if not exist "%PLUGIN_SRC%" (
  echo Missing plugin source: "%PLUGIN_SRC%"
  exit /b 1
)
echo Copying plugin to "%PLUGIN_DST%"
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$src=$env:PLUGIN_SRC; $dst=$env:PLUGIN_DST; New-Item -ItemType Directory -Force -Path (Split-Path $dst) | Out-Null; if (Test-Path $dst) { Remove-Item -Recurse -Force -LiteralPath $dst }; Copy-Item -Recurse -LiteralPath $src -Destination $dst"
if errorlevel 1 exit /b 1
echo Plugin installed without editing site-packages.
