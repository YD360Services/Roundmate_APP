@echo off
rem One-click launcher: creates the venv on first use, then runs stealth-verify with your arguments.
rem   stealth-verify.bat run            (default if no arguments)
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo First run: creating environment...
  python -m venv .venv || (echo Python 3.11+ is required on PATH & exit /b 2)
  ".venv\Scripts\python.exe" -m pip install -q -r requirements.txt || exit /b 2
)
if "%~1"=="" ( ".venv\Scripts\python.exe" -m stealth_verify run ) else ( ".venv\Scripts\python.exe" -m stealth_verify %* )
exit /b %ERRORLEVEL%
