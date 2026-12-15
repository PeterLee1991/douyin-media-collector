@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"

set "PY="
where python >nul 2>nul && set "PY=python"
if not defined PY (
  where py >nul 2>nul && set "PY=py -3"
)
if not defined PY (
  echo [ERROR] Python not found.
  echo Install Python 3.10+ from https://www.python.org/downloads/
  echo and check "Add python.exe to PATH" during setup.
  echo.
  pause
  exit /b 1
)

echo Using interpreter: %PY%
echo.
echo [1/2] Installing Python packages ...
%PY% -m pip install -r requirements.txt
if errorlevel 1 goto fail

echo.
echo [2/2] Browser engine ...
set "HASBROWSER="
if exist "%ProgramFiles%\Google\Chrome\Application\chrome.exe" set "HASBROWSER=1"
if exist "%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe" set "HASBROWSER=1"
if exist "%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe" set "HASBROWSER=1"
if defined HASBROWSER (
  echo Chrome / Edge detected - skip Playwright Chromium download.
) else (
  echo Downloading Playwright Chromium ...
  %PY% -m playwright install chromium
)

echo.
echo ============================================
echo  Done. Double-click run.bat to start.
echo ============================================
echo.
pause
exit /b 0

:fail
echo.
echo [ERROR] Package installation failed. Check the messages above.
echo.
pause
exit /b 1
