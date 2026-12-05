#!/usr/bin/env bash
# One-command SignalPilot update for Linux/macOS.
# Never touches .env secrets. Never closes exchange positions — restart only
# reloads the worker; open positions + existing SL/TP are re-adopted on startup.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

DRY_RUN=0
SKIP_TESTS=0
SKIP_RESTART=0
QUICK_TESTS=1

usage() {
  cat <<'EOF'
Usage: scripts/update.sh [--dry-run] [--skip-tests] [--skip-restart] [--full-tests]

  git fetch + pull (current branch)
  create/update .venv and pip install -e .
  migrate/clamp risk config (via signalpilot doctor / load_config)
  run quick pytest subset (or full with --full-tests)
  restart systemd signalpilot-trader / docker compose / plain run hint

Never modifies .env. Never places or cancels exchange orders.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --skip-tests) SKIP_TESTS=1 ;;
    --skip-restart) SKIP_RESTART=1 ;;
    --full-tests) QUICK_TESTS=0 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown arg: $1" >&2; usage; exit 2 ;;
  esac
  shift
done

log() { printf '[update] %s\n' "$*"; }
run() {
  if [[ "$DRY_RUN" -eq 1 ]]; then
    log "DRY-RUN: $*"
  else
    # shellcheck disable=SC2086
    eval "$@"
  fi
}

BRANCH="$(git rev-parse --abbrev-ref HEAD)"
log "branch=$BRANCH root=$ROOT dry_run=$DRY_RUN"

if [[ ! -f .env ]]; then
  log "note: no .env present (ok for paper); secrets are never written by this script"
else
  log "preserving existing .env (never overwritten)"
fi

run "git fetch --tags --prune origin"
run "git pull --ff-only origin \"$BRANCH\""

PYTHON="${PYTHON:-python3}"
if [[ ! -d .venv ]]; then
  log "creating .venv"
  run "\"$PYTHON\" -m venv .venv"
fi
# shellcheck disable=SC1091
if [[ "$DRY_RUN" -eq 0 ]]; then
  # shellcheck disable=SC1091
  source .venv/bin/activate
fi

run "python -m pip install -q --upgrade pip"
run "python -m pip install -q -e \".[exchange,dev]\""

# Config migration: load_config clamps + backups dangerous/old YAML. Prefer local.yaml.
CONFIG_PATH="configs/local.yaml"
if [[ ! -f "$CONFIG_PATH" ]]; then
  CONFIG_PATH="configs/example.yaml"
fi
log "config migration check: $CONFIG_PATH"
if [[ "$DRY_RUN" -eq 1 ]]; then
  log "DRY-RUN: python -c 'load_config($CONFIG_PATH)'"
else
  python - <<PY
from pathlib import Path
from signalpilot.config import load_config
from signalpilot.risk.safe_defaults import describe_risk_guards_active
cfg = load_config(Path("$CONFIG_PATH"), persist_migration=True)
print(describe_risk_guards_active(cfg))
PY
fi

if [[ "$SKIP_TESTS" -eq 0 ]]; then
  if [[ "$QUICK_TESTS" -eq 1 ]]; then
    log "running quick tests"
    run "python -m pytest -q tests/test_safe_defaults.py tests/test_portfolio_guards.py tests/test_update_script.py"
  else
    log "running full pytest"
    run "python -m pytest -q"
  fi
else
  log "skipping tests"
fi

restart_done=0
if [[ "$SKIP_RESTART" -eq 1 ]]; then
  log "skipping restart"
  restart_done=1
fi

if [[ "$restart_done" -eq 0 ]] && command -v systemctl >/dev/null 2>&1; then
  if systemctl list-unit-files signalpilot-trader.service >/dev/null 2>&1 \
      || systemctl status signalpilot-trader.service >/dev/null 2>&1; then
    if systemctl is-active --quiet signalpilot-trader.service 2>/dev/null \
        || systemctl is-enabled --quiet signalpilot-trader.service 2>/dev/null \
        || systemctl status signalpilot-trader.service >/dev/null 2>&1; then
      log "restarting systemd unit signalpilot-trader.service (positions kept; SL/TP re-adopted)"
      run "sudo -n systemctl restart signalpilot-trader.service || systemctl --user restart signalpilot-trader.service || sudo systemctl restart signalpilot-trader.service"
      restart_done=1
    fi
  fi
fi

if [[ "$restart_done" -eq 0 ]] && [[ -f docker-compose.yml || -f compose.yml ]]; then
  if command -v docker >/dev/null 2>&1; then
    if docker compose ps >/dev/null 2>&1; then
      log "restarting docker compose services (no down; positions untouched)"
      run "docker compose up -d --build"
      restart_done=1
    fi
  fi
fi

if [[ "$restart_done" -eq 0 ]]; then
  log "no systemd trader / docker compose detected."
  log "restart manually when ready: ./run.sh   OR   signalpilot start -c configs/local.yaml"
  log "open positions and existing SL/TP are re-adopted on the next start (never flattened by update)."
fi

log "done. Secrets in .env were not modified. No exchange orders were sent; open positions left untouched."
