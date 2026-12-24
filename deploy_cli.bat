@echo off
rem DeployKit CLI launcher (portable): prefers bundled runtime\python.exe, then py -3, then python
setlocal
cd /d "%~dp0"

set "PY="
if exist "%~dp0runtime\python.exe" set "PY=%~dp0runtime\python.exe"
if not defined PY (
  where py >nul 2>nul
  if not errorlevel 1 set "PY=py -3"
)
if not defined PY set "PY=python"

%PY% -c "import sys" >nul 2>nul
if errorlevel 1 (
  echo [DeployKit] Python not found. Install Python 3.9+ or run: python tools\build_portable_runtime.py
  pause
  exit /b 1
)

%PY% "%~dp0deploy.py" %*
