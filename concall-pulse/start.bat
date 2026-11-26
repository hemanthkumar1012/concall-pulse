@echo off
REM One-click start on Windows: creates a virtual environment, installs dependencies,
REM asks for the Gemini key once, then starts watcher + pipeline + UI + WebSocket.
cd /d "%~dp0"
if not exist .venv (
  echo Creating virtual environment...
  py -3 -m venv .venv || python -m venv .venv
)
call .venv\Scripts\activate.bat
python -m pip install -q --upgrade pip
python -m pip install -q -r requirements.txt
if not exist .env (
  copy .env.example .env >nul
  echo.
  echo Put your GEMINI_API_KEY in the .env file that just opened, save it, then run start.bat again.
  notepad .env
  exit /b 1
)
python -m concall up %*
