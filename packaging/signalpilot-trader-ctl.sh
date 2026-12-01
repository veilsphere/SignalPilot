#!/usr/bin/env bash
# Root-owned helper: narrow systemctl access for signalpilot-trader.service only.
set -euo pipefail

UNIT="signalpilot-trader.service"

usage() {
  echo "usage: $0 {start|stop|is-active|status|logs} [lines]" >&2
  exit 2
}

[[ $# -ge 1 ]] || usage
CMD="$1"
shift || true

case "$CMD" in
  start)
    systemctl start "$UNIT"
    ;;
  stop)
    systemctl stop "$UNIT"
    ;;
  is-active)
    systemctl is-active "$UNIT" || true
    ;;
  status)
    systemctl status "$UNIT" --no-pager || true
    ;;
  logs)
    LINES="${1:-200}"
    journalctl -u "$UNIT" -n "$LINES" --no-pager
    ;;
  *)
    usage
    ;;
esac