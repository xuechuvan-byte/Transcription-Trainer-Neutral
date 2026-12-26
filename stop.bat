@echo off
setlocal
cd /d "%~dp0" || exit /b 1
set "TEMP=%CD%\.runtime\tmp"
set "TMP=%TEMP%"
set "PORT=%~1"
if not defined PORT set "PORT=8520"
".venv\Scripts\python.exe" -B launcher.py stop "%PORT%"
exit /b %ERRORLEVEL%
