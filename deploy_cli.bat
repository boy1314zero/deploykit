@echo off
rem DeployKit CLI launcher (portable): prefers bundled runtime\python.exe, then py -3, then python
setlocal
cd /d "%~dp0"

set "PY="
set "PYARGS="
if exist "%~dp0runtime\python.exe" set "PY=%~dp0runtime\python.exe"
if not defined PY (
  where py >nul 2>nul
  if not errorlevel 1 (
    set "PY=py"
    set "PYARGS=-3"
  )
)
if not defined PY set "PY=python"

"%PY%" %PYARGS% -c "import sys, paramiko" >nul 2>nul
if errorlevel 1 (
  echo [DeployKit] No usable Python runtime found.
  echo             Bundled runtime should be at "%~dp0runtime\python.exe".
  echo             If it is missing or broken, rebuild it with: python tools\build_portable_runtime.py
  pause
  exit /b 1
)

"%PY%" %PYARGS% "%~dp0deploy.py" %*
