@echo off
setlocal
cd /d "%~dp0"
echo ==========================================
echo   StreamCutter - environment setup
echo ==========================================
echo.

if exist ".venv\Scripts\python.exe" goto deps

echo [1/3] Creating Python virtual environment...
py -3.12 -m venv .venv 2>nul
if exist ".venv\Scripts\python.exe" goto deps
python -m venv .venv
if exist ".venv\Scripts\python.exe" goto deps
echo.
echo Failed to create .venv. Install Python 3.10+ and run install.bat again.
pause
exit /b 1

:deps
echo [2/3] Installing Python dependencies (Flask, yt-dlp, faster-whisper)...
".venv\Scripts\python.exe" -m pip install --upgrade pip >nul 2>nul
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
  echo.
  echo Dependency installation failed. Check your internet connection.
  pause
  exit /b 1
)

echo [3/3] Checking ffmpeg and speech model...
".venv\Scripts\python.exe" setup_env.py
if errorlevel 1 (
  echo.
  echo ffmpeg setup failed. Download it manually and put ffmpeg.exe and ffprobe.exe into tools\ffmpeg.
  pause
  exit /b 1
)

echo.
echo Done! Now run start.bat
pause
endlocal
