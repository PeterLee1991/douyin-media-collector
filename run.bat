@echo off
setlocal
cd /d "%~dp0"

set "PY="
where python >nul 2>nul && set "PY=python"
if not defined PY (
  where py >nul 2>nul && set "PY=py -3"
)
if not defined PY (
  echo [ERROR] Python not found. Run install.bat first.
  pause
  exit /b 1
)

%PY% main.py
if errorlevel 1 (
  echo.
  echo Program exited with an error. See the messages above.
  pause
)
