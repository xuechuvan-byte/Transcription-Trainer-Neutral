@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if not "%CD:~0,2%"=="D:" exit /b 2
set "TEMP=%CD%\.runtime\tmp"
set "TMP=%TEMP%"
set "PIP_CACHE_DIR=%CD%\.runtime\pip-cache"
set "PIP_CONFIG_FILE=NUL"
set "PIP_DISABLE_PIP_VERSION_CHECK=1"
set "PYTHONDONTWRITEBYTECODE=1"
set "PYTHONUTF8=1"
if not exist "%TEMP%\" mkdir "%TEMP%" || exit /b 1
if not exist "%PIP_CACHE_DIR%\" mkdir "%PIP_CACHE_DIR%" || exit /b 1
set "BASE_PYTHON=%~1"
if not defined BASE_PYTHON set "BASE_PYTHON=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if not exist ".venv\Scripts\python.exe" (
  if not exist "%BASE_PYTHON%" (
    echo Python not found. Usage: install.bat "D:\path\to\python.exe"
    exit /b 2
  )
  "%BASE_PYTHON%" -B -m venv .venv || exit /b 1
)
".venv\Scripts\python.exe" -B -m pip --isolated --cache-dir "%PIP_CACHE_DIR%" --disable-pip-version-check install -r requirements.txt
exit /b %ERRORLEVEL%
