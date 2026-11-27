@echo off
rem ===========================================================================
rem  Bootleg Claude - build a single windowed .exe with PyInstaller.
rem
rem  Run from the gemini-agent root so the FLAT engine modules
rem  (switching_agent, model_manager, router, config, ...) are on the analysis
rem  path. The HTML/CSS/JS UI is embedded in gui.py as a string, so there is NO
rem  --add-data / _MEIPASS path juggling and no data-file to go stale.
rem
rem  Usage:
rem     build.bat            -> windowed onefile  -> dist\BootlegClaude.exe
rem     build.bat console    -> SAME but WITH a console window, for reading a
rem                             ModuleNotFoundError when the windowed exe dies
rem                             silently on first run. Add the missing
rem                             --hidden-import here, then rebuild windowed.
rem ===========================================================================
setlocal
cd /d "%~dp0"

set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" (
  echo [build] venv python not found at "%PY%".
  echo         Create the venv and install deps first ^(see requirements.txt^).
  exit /b 1
)

echo [build] ensuring PyInstaller is installed in the venv...
"%PY%" -m pip install --quiet "pyinstaller>=6.0" || exit /b 1

rem Windowed (default) unless the first arg is "console".
set "WINFLAG=--windowed"
if /I "%~1"=="console" set "WINFLAG=--console"
echo [build] mode: %WINFLAG%

"%PY%" -m PyInstaller --noconfirm --clean %WINFLAG% --onefile ^
  --name BootlegClaude ^
  --hidden-import webview.platforms.edgechromium ^
  --hidden-import brains.ollama_brain ^
  --hidden-import brains.gemini_brain ^
  --collect-submodules brains ^
  --collect-submodules tools ^
  --collect-submodules core ^
  --collect-all google.genai ^
  --collect-all openai ^
  --collect-all paramiko ^
  gui.py || exit /b 1

echo.
echo [build] done -^> "%~dp0dist\BootlegClaude.exe"
endlocal
