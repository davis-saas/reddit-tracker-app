@echo off
setlocal DisableDelayedExpansion
rem Double-click this file once: it gives Reddit Tracker its own icon and opens it. After that, use the icon.

rem Always the whole path: Windows can't change to a folder on the network
if not exist "%~dp0reddit_tracker.py" (
  echo Unzip the whole folder first: right-click the zip, choose Extract All..., then open the new folder, then the reddit-tracker-app-main folder inside it, and double-click start-windows.bat.
  pause
  exit /b 1
)

echo Looking for Python. On a new computer this can take a few minutes.
rem Python from python.org puts "py" in this folder, which isn't always in the PATH, and installs the rest at its first
rem use. That can take a while and go wrong, so here it's not hidden. (CONFIRM: it doesn't wait for answers.)
set "PATH=%PATH%;%LOCALAPPDATA%\Microsoft\WindowsApps"
set "PYTHON_MANAGER_CONFIRM=false"
where pymanager >nul 2>&1 && py -3 -c "pass"
set "PY="
py -3 -c "import sys; sys.exit(sys.version_info<(3,9))" >nul 2>&1
if not errorlevel 1 set "PY=py -3"
if not defined PY (
  python -c "import sys; sys.exit(sys.version_info<(3,9))" >nul 2>&1
  if not errorlevel 1 set "PY=python"
)
if not defined PY (
  echo Reddit Tracker needs Python 3.9 or newer. It's free: open https://www.python.org/downloads/ and click the big button, open the file it downloads and click Install. If a window then asks questions, press Enter at each one until it closes. Then double-click this file again.
  pause
  exit /b 1
)

set "MADE="
if not "%~1"=="" goto window
%PY% "%~dp0reddit_tracker.py" --make-icon
set "MADE=%errorlevel%"
if "%MADE%"=="0" goto done
if "%MADE%"=="3" goto done
echo Starting Reddit Tracker in this window instead.

:window
%PY% "%~dp0reddit_tracker.py" %*
if defined MADE goto done
if not "%errorlevel%"=="0" pause
exit /b

:done
pause
exit /b 0
