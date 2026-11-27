@echo off
rem ---------------------------------------------------------------------------
rem  AI Suite (Windows). Opens the app; the very first time it runs setup.py,
rem  which makes the app's own Python folder (.venv) and installs what it needs.
rem  macOS: "AI Suite.command".  Linux: ./ai-suite.sh
rem ---------------------------------------------------------------------------
cd /d "%~dp0"
rem  A ready-to-run copy brings its own Python in .venv: the first time, setup.py runs with it
rem  (nothing to download) and removes .venv\first-run.
if exist "%~dp0.venv\first-run" if exist "%~dp0.venv\Scripts\python.exe" (
  echo First time here: getting AI Suite ready. Everything it needs came with it - nothing to download.
  echo.
  "%~dp0.venv\Scripts\python.exe" "%~dp0setup.py"
  goto :done
)
if exist "%~dp0.venv\Scripts\pythonw.exe" (
  start "AI Suite" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0suite.py"
  exit /b 0
)
echo First time here: setting up AI Suite. This takes a few minutes.
echo.
where py >nul 2>nul
if %errorlevel%==0 (
  py -3 "%~dp0setup.py"
  goto :done
)
where python >nul 2>nul
if %errorlevel%==0 (
  python "%~dp0setup.py"
  goto :done
)
echo AI Suite needs Python 3.9 or newer, and it isn't installed.
echo Get it from https://www.python.org/downloads/ - tick "Add python.exe to PATH" -
echo then double-click "AI Suite.bat" again.
:done
echo.
pause
