@echo off
rem Started by the browser for the AI Suite extension (browser_setup.py registers it). Not for double-clicking.
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" -u "%~dp0browser_host.py" %*
