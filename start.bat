@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if not "%CD:~0,2%"=="D:" exit /b 2
set "TEMP=%CD%\.runtime\tmp"
set "TMP=%TEMP%"
set "PYTHONDONTWRITEBYTECODE=1"
set "PYTHONUTF8=1"
if not exist "%TEMP%\" mkdir "%TEMP%" || exit /b 1
set "PORT=%~1"
if not defined PORT set "PORT=8520"
if not exist ".venv\Scripts\python.exe" (
  echo Run install.bat first.
  exit /b 2
)
".venv\Scripts\python.exe" -B launcher.py start "%PORT%"
exit /b %ERRORLEVEL%
