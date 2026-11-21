#!/usr/bin/env bash
# One-click SignalPilot GUI launcher (Linux / macOS).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"

PYTHON="${PYTHON:-python3}"
if [[ ! -d .venv ]]; then
  echo "Creating virtualenv (.venv)…"
  "$PYTHON" -m venv .venv
fi
# shellcheck disable=SC1091
source .venv/bin/activate
python -m pip install -q --upgrade pip
python -m pip install -q -e ".[exchange]"

HOST="${SIGNALPILOT_GUI_HOST:-127.0.0.1}"
PORT="${SIGNALPILOT_GUI_PORT:-8765}"
echo "Starting SignalPilot GUI on http://${HOST}:${PORT}/ …"
exec python -m signalpilot gui --host "$HOST" --port "$PORT"
