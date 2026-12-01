#!/usr/bin/env bash
# One-line-ish Ubuntu/Debian install for headless SignalPilot GUI (loopback only).
# Usage: curl -fsSL … | bash   OR   sudo bash install_server.sh
set -euo pipefail

APP_DIR="${SIGNALPILOT_APP_DIR:-/opt/signalpilot}"
APP_USER="${SIGNALPILOT_USER:-signalpilot}"
# Public repo: https://github.com/veilsphere/SignalPilot
REPO_URL="${SIGNALPILOT_REPO:-}"

if [[ "$(id -u)" -ne 0 ]]; then
  echo "Re-run with sudo: sudo bash install_server.sh" >&2
  exit 1
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y --no-install-recommends python3 python3-venv python3-pip git ca-certificates

if ! id -u "$APP_USER" >/dev/null 2>&1; then
  useradd --system --create-home --home-dir "$APP_DIR" --shell /usr/sbin/nologin "$APP_USER"
fi

mkdir -p "$APP_DIR"
if [[ -n "$REPO_URL" ]]; then
  if [[ ! -d "$APP_DIR/.git" ]]; then
    git clone "$REPO_URL" "$APP_DIR"
  fi
else
  # Copy from the directory containing this script when installing from a checkout.
  SRC="$(cd "$(dirname "$0")" && pwd)"
  if [[ "$SRC" != "$APP_DIR" ]]; then
    # rsync -a preserves the source owner (often uid 1000). The GUI runs as
    # $APP_USER, so never leave the tree owned by the deploying user. Do not
    # overwrite an existing .env, data/, or configs/local.yaml.
    rsync -a \
      --exclude .venv \
      --exclude data \
      --exclude .git \
      --exclude .env \
      --exclude .env.* \
      --exclude configs/local.yaml \
      "$SRC"/ "$APP_DIR"/
  fi
fi

cd "$APP_DIR"
python3 -m venv .venv
# shellcheck disable=SC1091
source .venv/bin/activate
pip install -U pip
pip install -e ".[exchange]"

mkdir -p "$APP_DIR/data" "$APP_DIR/configs"
if [[ ! -f "$APP_DIR/.env" ]]; then
  cp "$APP_DIR/.env.example" "$APP_DIR/.env"
fi
# Required after every rsync/copy: otherwise Setup POST cannot write
# configs/local.yaml and the dashboard returns HTTP 500.
chown -R "$APP_USER:$APP_USER" "$APP_DIR"
chmod 600 "$APP_DIR/.env" || true

install -m 644 "$APP_DIR/packaging/signalpilot.service" /etc/systemd/system/signalpilot.service
systemctl daemon-reload
systemctl enable --now signalpilot.service

echo
echo "SignalPilot GUI listening on 127.0.0.1:8765"
echo "From your laptop:  ssh -L 8765:127.0.0.1:8765 USER@SERVER"
echo "Then open:         http://127.0.0.1:8765/"
echo "Default mode is paper. No withdrawal keys. See DISCLAIMER.md."
