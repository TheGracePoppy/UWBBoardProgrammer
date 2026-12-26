@echo off
setlocal
cd /d "%~dp0"
powershell.exe -NoProfile -File "%~dp0tools\open_2100.ps1"
if errorlevel 1 pause
