# One-click SignalPilot GUI launcher (Windows PowerShell).
$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

if (-not (Test-Path ".venv")) {
  Write-Host "Creating virtualenv (.venv)..."
  py -3 -m venv .venv
  if (-not $?) { python -m venv .venv }
}

& .\.venv\Scripts\Activate.ps1
python -m pip install -q --upgrade pip
python -m pip install -q -e ".[exchange]"

$hostAddr = if ($env:SIGNALPILOT_GUI_HOST) { $env:SIGNALPILOT_GUI_HOST } else { "127.0.0.1" }
$port = if ($env:SIGNALPILOT_GUI_PORT) { $env:SIGNALPILOT_GUI_PORT } else { "8765" }

Write-Host "Starting SignalPilot GUI on http://${hostAddr}:${port}/ ..."
python -m signalpilot gui --host $hostAddr --port $port
