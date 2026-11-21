@echo off
REM One-click SignalPilot GUI launcher (Windows CMD).
setlocal
cd /d "%~dp0"

if not exist .venv (
  echo Creating virtualenv (.venv)...
  py -3 -m venv .venv
  if errorlevel 1 python -m venv .venv
)

call .venv\Scripts\activate.bat
python -m pip install -q --upgrade pip
python -m pip install -q -e ".[exchange]"

if "%SIGNALPILOT_GUI_HOST%"=="" set SIGNALPILOT_GUI_HOST=127.0.0.1
if "%SIGNALPILOT_GUI_PORT%"=="" set SIGNALPILOT_GUI_PORT=8765

echo Starting SignalPilot GUI on http://%SIGNALPILOT_GUI_HOST%:%SIGNALPILOT_GUI_PORT%/ ...
python -m signalpilot gui --host %SIGNALPILOT_GUI_HOST% --port %SIGNALPILOT_GUI_PORT%
endlocal
