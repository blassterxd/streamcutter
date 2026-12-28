@echo off
setlocal
title StreamCutter
cd /d "%~dp0"
set "PYTHONUTF8=1"

if not exist ".venv\Scripts\python.exe" (
  echo Environment not found. Running install.bat ...
  call install.bat
)

if not exist ".venv\Scripts\python.exe" (
  echo.
  echo Python environment is missing. Run install.bat manually.
  pause
  exit /b 1
)

".venv\Scripts\python.exe" app.py --open
if errorlevel 1 (
  echo.
  echo StreamCutter exited with an error. See messages above.
  pause
)
endlocal
