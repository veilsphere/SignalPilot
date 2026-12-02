#!/usr/bin/env bash
# Reproducible deploy of the committed git HEAD to a SignalPilot server.
#
#   scripts/deploy.sh <ssh-host> [--restart-trader] [--allow-dirty] [--dry-run]
#
# What it does (nothing else):
#   1. Packs exactly `git HEAD` (git archive) - no stray local files, no caches.
#   2. Uploads it to a staging dir on the server and runs
#      scripts/smoke_check.py --inproc there (server Python + server SQLite +
#      a *copy* of the live DB). If that fails, the live install is untouched.
#   3. Backs up the current code to /opt/signalpilot-backups/code-<ts>.tgz,
#      rsyncs the release over /opt/signalpilot with --delete, never touching
#      .env*, data/, logs/, .venv/ or configs/local.yaml. Writes REVISION.
#   4. Re-installs Python deps only if pyproject.toml changed; refreshes unit
#      files, logrotate and journald caps; restarts the GUI and Telegram units.
#      The trading worker is restarted ONLY with --restart-trader.
#   5. Post-checks http://127.0.0.1:<port>/healthz + /login and the journal;
#      on failure it restores the backup automatically and restarts the GUI.
set -euo pipefail

HOST=""
RESTART_TRADER=0
ALLOW_DIRTY=0
DRY_RUN=0
APP_DIR="${SIGNALPILOT_APP_DIR:-/opt/signalpilot}"
PORT="${SIGNALPILOT_GUI_PORT:-8765}"

for arg in "$@"; do
  case "$arg" in
    --restart-trader) RESTART_TRADER=1 ;;
    --allow-dirty) ALLOW_DIRTY=1 ;;
    --dry-run) DRY_RUN=1 ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    -*) echo "Unknown option: $arg" >&2; exit 2 ;;
    *) HOST="$arg" ;;
  esac
done
[[ -n "$HOST" ]] || { echo "Usage: scripts/deploy.sh <ssh-host> [--restart-trader] [--allow-dirty] [--dry-run]" >&2; exit 2; }

cd "$(git rev-parse --show-toplevel)"
if [[ $ALLOW_DIRTY -eq 0 && -n "$(git status --porcelain)" ]]; then
  echo "Working tree is not clean. Commit first (or --allow-dirty; only HEAD is deployed anyway)." >&2
  exit 1
fi
SHA="$(git rev-parse --short=12 HEAD)"
BRANCH="$(git rev-parse --abbrev-ref HEAD)"
STAGE="/tmp/signalpilot-release-$SHA"
echo "Deploying $BRANCH@$SHA to $HOST:$APP_DIR"

git archive --format=tar HEAD | ssh "$HOST" "rm -rf '$STAGE' && mkdir -p '$STAGE' && tar -x -C '$STAGE' && printf '%s %s\n' '$SHA' '$BRANCH' > '$STAGE/REVISION'"

ssh "$HOST" APP_DIR="$APP_DIR" STAGE="$STAGE" PORT="$PORT" RESTART_TRADER="$RESTART_TRADER" DRY_RUN="$DRY_RUN" 'bash -s' <<'REMOTE'
set -euo pipefail
cd "$APP_DIR"
PY="$APP_DIR/.venv/bin/python"

echo "== pre-check: release against server SQLite and a copy of the live DB"
if ! PRE_OUT="$(PYTHONPATH="$STAGE" "$PY" "$STAGE/scripts/smoke_check.py" --inproc \
     --db "$APP_DIR/data/signalpilot.db" --config "$APP_DIR/configs/local.yaml" 2>&1)"; then
  printf '%s\n' "$PRE_OUT" | grep -E '^(FAIL|SMOKE|sqlite)|Error' >&2 || true
  echo "Pre-check FAILED; live install untouched." >&2
  exit 1
fi
printf '%s\n' "$PRE_OUT" | grep -E '^(SMOKE|sqlite)' || true

RSYNC_EXCLUDES=(--exclude /.venv/ --exclude /data/ --exclude /logs/ --exclude /.env --exclude '/.env.*'
  --exclude /configs/local.yaml --exclude '__pycache__/' --exclude '*.egg-info/')
echo "== files that differ from the release (would be changed/removed):"
rsync -ani --delete "${RSYNC_EXCLUDES[@]}" "$STAGE"/ "$APP_DIR"/ | grep -v '^\.' | head -50 || true
if [[ "$DRY_RUN" == 1 ]]; then echo "Dry run: stopping here."; exit 0; fi

TS="$(date +%Y%m%d-%H%M%S)"
mkdir -p /opt/signalpilot-backups
BACKUP="/opt/signalpilot-backups/code-$TS.tgz"
tar --exclude=./.venv --exclude=./data --exclude=./logs --exclude=./.env --exclude='./.env.*' \
    --exclude='*/__pycache__' -czf "$BACKUP" -C "$APP_DIR" .
ls -1t /opt/signalpilot-backups/code-*.tgz | tail -n +11 | xargs -r rm -f   # keep 10
echo "Backup: $BACKUP"

OLD_PYPROJECT="$(sha256sum pyproject.toml 2>/dev/null | cut -d' ' -f1 || true)"
rsync -a --delete "${RSYNC_EXCLUDES[@]}" "$STAGE"/ "$APP_DIR"/
chown -R signalpilot:signalpilot "$APP_DIR"
chmod 600 "$APP_DIR/.env" 2>/dev/null || true
if [[ "$OLD_PYPROJECT" != "$(sha256sum pyproject.toml | cut -d' ' -f1)" ]]; then
  echo "== pyproject.toml changed: reinstalling deps"
  "$APP_DIR/.venv/bin/pip" install -q -e ".[exchange]"
  chown -R signalpilot:signalpilot "$APP_DIR"
fi

install -m 644 packaging/signalpilot.service /etc/systemd/system/signalpilot.service
install -m 644 packaging/signalpilot-telegram.service /etc/systemd/system/signalpilot-telegram.service
install -m 644 packaging/signalpilot-trader.service /etc/systemd/system/signalpilot-trader.service
install -m 755 packaging/signalpilot-trader-ctl.sh /usr/local/bin/signalpilot-trader-ctl
install -m 644 packaging/logrotate-signalpilot /etc/logrotate.d/signalpilot
mkdir -p /etc/systemd/journald.conf.d
if ! cmp -s packaging/journald-signalpilot.conf /etc/systemd/journald.conf.d/signalpilot.conf; then
  install -m 644 packaging/journald-signalpilot.conf /etc/systemd/journald.conf.d/signalpilot.conf
  systemctl restart systemd-journald || true
fi
systemctl daemon-reload

START="$(date '+%Y-%m-%d %H:%M:%S')"
systemctl restart signalpilot.service
systemctl is-enabled --quiet signalpilot-telegram.service && systemctl restart signalpilot-telegram.service || true
if [[ "$RESTART_TRADER" == 1 ]] && systemctl is-active --quiet signalpilot-trader.service; then
  echo "== restarting trading worker (--restart-trader)"
  systemctl restart signalpilot-trader.service
elif systemctl is-active --quiet signalpilot-trader.service; then
  echo "NOTE: trading worker keeps running the previous code until restarted (use --restart-trader)."
fi

echo "== post-check"
ok=0
for _ in $(seq 1 20); do
  if "$PY" scripts/smoke_check.py --url "http://127.0.0.1:$PORT" >/dev/null 2>&1; then ok=1; break; fi
  sleep 1
done
sleep 2
if journalctl -u signalpilot.service --since "$START" --no-pager | grep -q 'Traceback'; then
  echo "Traceback found in the GUI journal since restart:" >&2
  journalctl -u signalpilot.service --since "$START" --no-pager | grep -B2 -A8 'Traceback' | tail -40 >&2
  ok=0
fi
for unit in signalpilot-telegram.service signalpilot-trader.service; do
  if journalctl -u "$unit" --since "$START" --no-pager | grep -q 'Traceback'; then
    echo "WARNING: Traceback in $unit since restart (not rolled back; inspect with journalctl -u $unit)." >&2
  fi
done
if [[ $ok -ne 1 ]]; then
  echo "Post-check FAILED: restoring $BACKUP" >&2
  tar -xzf "$BACKUP" -C "$APP_DIR"
  chown -R signalpilot:signalpilot "$APP_DIR"
  systemctl restart signalpilot.service
  echo "GUI restored. If --restart-trader was used, restart the trader again to load the restored code." >&2
  exit 1
fi
systemctl --no-pager --plain is-active signalpilot.service signalpilot-telegram.service signalpilot-trader.service || true
rm -rf "$STAGE"
echo "DEPLOY OK: $(cat "$APP_DIR/REVISION")"
REMOTE
