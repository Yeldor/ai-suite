@echo off
rem ---------------------------------------------------------------------------
rem  Start this computer's host server so other computers on the network can use
rem  its cards (Windows). Nothing to install. Keep this window open while sharing.
rem  macOS: "Start host.command".  Linux: ./start-host.sh
rem ---------------------------------------------------------------------------
cd /d "%~dp0"
title AI Suite host
if exist "%~dp0.venv\Scripts\python.exe" (
  "%~dp0.venv\Scripts\python.exe" "%~dp0start_host.py" %*
  goto :done
)
where py >nul 2>nul
if %errorlevel%==0 (
  py -3 "%~dp0start_host.py" %*
  goto :done
)
where python >nul 2>nul
if %errorlevel%==0 (
  python "%~dp0start_host.py" %*
  goto :done
)
echo The host server needs Python 3.9 or newer, and it isn't installed.
echo Get it from https://www.python.org/downloads/ - tick "Add python.exe to PATH".
:done
echo.
pause
