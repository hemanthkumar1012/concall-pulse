@echo off
REM Fetch the last two concall transcripts of every watch-list company from NSE/BSE,
REM summarise and compare them, and copy the outputs into samples\ (run from an Indian network).
cd /d "%~dp0"
if not exist .venv (
  py -3 -m venv .venv || python -m venv .venv
)
call .venv\Scripts\activate.bat
python -m pip install -q -r requirements.txt
if not exist .env (
  copy .env.example .env >nul
  echo Put your GEMINI_API_KEY in .env, save it, then run make_samples.bat again.
  notepad .env
  exit /b 1
)
python -m concall doctor
python -m concall backfill --latest 2 --days 200
python -m concall export-samples
echo.
echo Done. Sample outputs are in the samples folder.
