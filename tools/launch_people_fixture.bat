@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0launch_people_fixture.ps1" %*
