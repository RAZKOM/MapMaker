@echo off
rem Starts MapMaker and opens it in your browser. First run sets up the Python environment.
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Setting up Python environment, this takes a minute...
  python -m venv .venv || goto :fail
  ".venv\Scripts\python.exe" -m pip install -q --upgrade pip
  ".venv\Scripts\python.exe" -m pip install -q -r requirements.txt || goto :fail
)
if not exist ".env" copy /y ".env.example" ".env" >nul
start "" "http://localhost:8642"
".venv\Scripts\python.exe" run.py
goto :eof
:fail
echo Setup failed. Is Python 3.11+ installed and on PATH?
pause
