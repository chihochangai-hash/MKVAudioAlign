@echo off
cd /d "%~dp0"
set "SCRIPT=%~dp0align_app.py"
set "PYW=C:\Program Files\Python314\pythonw.exe"
if not exist "%PYW%" set "PYW="
if not defined PYW (
  where pythonw >nul 2>&1
  if errorlevel 1 (
    echo pythonw.exe not found
    pause
    exit /b 1
  )
  start "" pythonw "%SCRIPT%" %*
  exit /b 0
)
start "" "%PYW%" "%SCRIPT%" %*
