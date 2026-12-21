@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo [MVP] Missing .venv. Create it and install requirements first.
  echo   python -m venv .venv
  echo   .venv\Scripts\python -m pip install -r requirements.txt
  pause
  exit /b 1
)
echo [MVP] Starting http://127.0.0.1:8001
echo [MVP] Keep this window open; close it to stop the server.
".venv\Scripts\python.exe" -m uvicorn app.main:app --host 127.0.0.1 --port 8001
pause
