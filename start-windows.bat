@echo off
setlocal DisableDelayedExpansion
rem Double-click this file once: it gives Reddit Tracker its own icon and opens it. After that, use the icon.
cd /d "%~dp0"

if not exist "reddit_tracker.py" (
  echo Unzip the whole folder first: right-click the zip, choose Extract All..., then open the new folder, then the reddit-tracker-app-main folder inside it, and double-click start-windows.bat.
  pause
  exit /b 1
)

echo Looking for Python. On a new computer this can take a few minutes.
set "PY="
py -3 -c "import sys; sys.exit(sys.version_info<(3,9))" >nul 2>&1
if not errorlevel 1 set "PY=py -3"
if not defined PY (
  python -c "import sys; sys.exit(sys.version_info<(3,9))" >nul 2>&1
  if not errorlevel 1 set "PY=python"
)
if not defined PY (
  echo Reddit Tracker needs Python 3.9 or newer. Get it free from https://www.python.org/downloads/ ^(if the installer shows "Add python.exe to PATH", tick it^), then double-click this file again.
  pause
  exit /b 1
)

if not "%~1"=="" goto window
%PY% reddit_tracker.py --make-icon
set "MADE=%errorlevel%"
if "%MADE%"=="0" goto done
if "%MADE%"=="3" goto done
echo Starting Reddit Tracker in this window instead.

:window
%PY% reddit_tracker.py %*
if not "%errorlevel%"=="0" pause
exit /b

:done
pause
exit /b 0
