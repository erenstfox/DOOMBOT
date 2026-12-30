@echo off
setlocal EnableDelayedExpansion
title DOOMBOT
cd /d "%~dp0"

if not exist "doombot.py" (
  echo [x] doombot.py is missing next to this file.
  pause
  exit /b 1
)

set "PY="
py -3 -c "import sys" >nul 2>nul && set "PY=py -3"
if not defined PY python -c "import sys" >nul 2>nul && set "PY=python"
if defined PY goto deps

echo [!] Python not found. Downloading the official installer...
set "INST=%TEMP%\doombot-python.exe"
if exist "%INST%" del /q "%INST%" >nul 2>nul
where curl >nul 2>nul
if not errorlevel 1 (
  curl -sSL -o "%INST%" "https://www.python.org/ftp/python/3.12.7/python-3.12.7-amd64.exe"
) else (
  powershell -NoProfile -ExecutionPolicy Bypass -Command "Invoke-WebRequest -UseBasicParsing -Uri 'https://www.python.org/ftp/python/3.12.7/python-3.12.7-amd64.exe' -OutFile '%INST%'"
)
if not exist "%INST%" (
  echo [x] Download failed. Install Python from python.org
  pause
  exit /b 1
)

echo [!] Installing Python...
"%INST%" /quiet InstallAllUsers=0 PrependPath=1 Include_launcher=1 Include_test=0

set /a TRIES=0
:waitpy
set "PY="
py -3 -c "import sys" >nul 2>nul && set "PY=py -3"
if not defined PY python -c "import sys" >nul 2>nul && set "PY=python"
if defined PY goto deps
set /a TRIES+=1
if %TRIES% GEQ 60 (
  echo [x] Python install did not finish. Reboot and rerun.
  pause
  exit /b 1
)
timeout /t 3 /nobreak >nul
goto waitpy

:deps
%PY% -m pip install --quiet --disable-pip-version-check requests >nul 2>nul
%PY% -m pip install --quiet --disable-pip-version-check tls_client >nul 2>nul
if "%~1"=="" (
  echo [*] Starting DOOMBOT dashboard - the browser opens automatically...
  %PY% doombot.py --web
) else (
  %PY% doombot.py %*
)
pause
