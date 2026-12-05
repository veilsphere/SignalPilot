# One-command SignalPilot update for Windows PowerShell.
# Never touches .env secrets. Never closes exchange positions — restart only
# reloads the worker; open positions + existing SL/TP are re-adopted on startup.
[CmdletBinding()]
param(
    [switch]$DryRun,
    [switch]$SkipTests,
    [switch]$SkipRestart,
    [switch]$FullTests
)

$ErrorActionPreference = "Stop"
$Root = Resolve-Path (Join-Path $PSScriptRoot "..")
Set-Location $Root

function Write-UpdateLog([string]$Message) {
    Write-Host "[update] $Message"
}

function Invoke-UpdateStep([string]$Command) {
    if ($DryRun) {
        Write-UpdateLog "DRY-RUN: $Command"
    } else {
        Invoke-Expression $Command
    }
}

$Branch = (git rev-parse --abbrev-ref HEAD).Trim()
Write-UpdateLog "branch=$Branch root=$Root dry_run=$DryRun"

if (-not (Test-Path ".env")) {
    Write-UpdateLog "note: no .env present (ok for paper); secrets are never written by this script"
} else {
    Write-UpdateLog "preserving existing .env (never overwritten)"
}

Invoke-UpdateStep "git fetch --tags --prune origin"
Invoke-UpdateStep "git pull --ff-only origin $Branch"

$Python = if ($env:PYTHON) { $env:PYTHON } else { "python" }
if (-not (Test-Path ".venv")) {
    Write-UpdateLog "creating .venv"
    Invoke-UpdateStep "$Python -m venv .venv"
}

$VenvPython = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $VenvPython)) {
    $VenvPython = Join-Path $Root ".venv\bin\python"
}

Invoke-UpdateStep "& '$VenvPython' -m pip install -q --upgrade pip"
Invoke-UpdateStep "& '$VenvPython' -m pip install -q -e '.[exchange,dev]'"

$ConfigPath = "configs\local.yaml"
if (-not (Test-Path $ConfigPath)) {
    $ConfigPath = "configs\example.yaml"
}
Write-UpdateLog "config migration check: $ConfigPath"
if ($DryRun) {
    Write-UpdateLog "DRY-RUN: load_config($ConfigPath)"
} else {
    & $VenvPython -c @"
from pathlib import Path
from signalpilot.config import load_config
from signalpilot.risk.safe_defaults import describe_risk_guards_active
cfg = load_config(Path(r'$ConfigPath'), persist_migration=True)
print(describe_risk_guards_active(cfg))
"@
}

if (-not $SkipTests) {
    if ($FullTests) {
        Write-UpdateLog "running full pytest"
        Invoke-UpdateStep "& '$VenvPython' -m pytest -q"
    } else {
        Write-UpdateLog "running quick tests"
        Invoke-UpdateStep "& '$VenvPython' -m pytest -q tests/test_safe_defaults.py tests/test_portfolio_guards.py tests/test_update_script.py"
    }
} else {
    Write-UpdateLog "skipping tests"
}

$restartDone = $false
if ($SkipRestart) {
    Write-UpdateLog "skipping restart"
    $restartDone = $true
}

if (-not $restartDone) {
    $compose = Get-Command docker -ErrorAction SilentlyContinue
    if ($compose -and ((Test-Path "docker-compose.yml") -or (Test-Path "compose.yml"))) {
        Write-UpdateLog "restarting docker compose services (no down; positions untouched)"
        Invoke-UpdateStep "docker compose up -d --build"
        $restartDone = $true
    }
}

if (-not $restartDone) {
    Write-UpdateLog "no docker compose restart detected."
    Write-UpdateLog "restart manually when ready: .\run.ps1   OR   signalpilot start -c configs/local.yaml"
    Write-UpdateLog "open positions and existing SL/TP are re-adopted on the next start (never flattened by update)."
}

Write-UpdateLog "done. Secrets in .env were not modified. No exchange orders were sent; open positions left untouched."
