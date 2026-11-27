@echo off
rem ---------------------------------------------------------------------------
rem  Bootleg Claude - double-click launcher (dev use).
rem  Runs gui.py with the venv's pythonw.exe (NO console window) from this dir,
rem  so the flat engine imports (switching_agent, model_manager, ...) resolve.
rem  "start" detaches the process and lets this .bat window close immediately.
rem ---------------------------------------------------------------------------
cd /d "%~dp0"
start "Bootleg Claude" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0gui.py"
exit
