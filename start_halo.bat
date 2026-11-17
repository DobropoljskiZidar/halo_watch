@echo off
rem Starts the Halo watcher in a minimized window.
rem To run it at login, put a shortcut to this file in the Windows Startup folder (Win + R, shell:startup).

if not "%~1"=="min" (
  start "Halo watcher" /min cmd /k ""%~f0" min"
  exit /b
)

cd /d "%~dp0"
title Halo watcher
if not exist "venv\Scripts\python.exe" (
  echo Could not find venv\Scripts\python.exe in %cd%
  echo Create it first:  python -m venv venv  and  venv\Scripts\pip install -r requirements.txt
  goto :eof
)
"venv\Scripts\python.exe" app.py --no-browser