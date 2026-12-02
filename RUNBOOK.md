# Operator Runbook

## Install

From the repository root:

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev,exchange,gui]"
```

Copy `.env.example` → `.env` (never commit). Set permissions `chmod 600 .env`.

## Updating a server install

**Preferred: `scripts/deploy.sh <ssh-host>`** (from a clean checkout). It deploys exactly
the committed `git HEAD`, first runs `scripts/smoke_check.py --inproc` on the server
(server Python + server SQLite + a copy of the live DB; catches SQL the server's older
SQLite rejects), backs up the current code to `/opt/signalpilot-backups/`, syncs with
`--delete` (never touching `.env*`, `data/`, `logs/`, `.venv/`, `configs/local.yaml`),
writes `/opt/signalpilot/REVISION`, restarts GUI + Telegram, then checks `/healthz`,
`/login` and the GUI journal and rolls back automatically on failure. The trading worker
is restarted only with `--restart-trader`. Use `--dry-run` to see what would change.

Server-specific settings (bind address, HTTPS proxy) live only in systemd drop-ins under
`/etc/systemd/system/signalpilot.service.d/`; the unit files in `packaging/` are canonical
(`127.0.0.1`). For remote access use `scripts/setup-nginx-ssl.sh` (see README) instead of
binding `0.0.0.0`.

Manual alternative:

The systemd unit runs as `signalpilot`. A root `rsync -a` keeps the source file
owner (often uid 1000), so Setup cannot create `configs/local.yaml` and the
dashboard returns HTTP 500 until ownership is fixed.

After every copy to `/opt/signalpilot`:

```bash
# Do not overwrite .env, data/, or configs/local.yaml.
rsync -a --exclude .venv --exclude data --exclude .git \
  --exclude .env --exclude .env.* --exclude configs/local.yaml \
  /path/to/checkout/ /opt/signalpilot/
chown -R signalpilot:signalpilot /opt/signalpilot
chmod 600 /opt/signalpilot/.env
systemctl restart signalpilot.service   # GUI only; leave paper/live mode unchanged
systemctl restart signalpilot-telegram.service   # getUpdates owner (when enabled)
```

`install_server.sh` already performs this chown/chmod after its rsync. Default
mode stays paper; do not start live from a deploy.

Re-running `install_server.sh` is an update, not a stop of trading: it
installs the unit files, then runs `systemctl disable signalpilot-trader.service`
**without** `--now`. If the trader is already active, the script prints a
warning and leaves it running. It never runs `systemctl stop` or `restart` on
`signalpilot-trader.service`.

### Systemd units (server)

| Unit | Role | Boot default |
|------|------|----------------|
| `signalpilot.service` | GUI dashboard (`127.0.0.1:8765`); sets `SIGNALPILOT_TRADER_UNIT` and `SIGNALPILOT_TELEGRAM_POLL_OWNER=worker` | enabled |
| `signalpilot-telegram.service` | Sole Telegram `getUpdates` + digest (`signalpilot telegram-worker`) | enabled by install script |
| `signalpilot-trader.service` | Trading worker (`signalpilot trader-service`); **not** enabled on boot | installed, **disabled on boot** (re-running the installer does not stop a running trader) |

The GUI does **not** poll Telegram when `SIGNALPILOT_TELEGRAM_POLL_OWNER=worker`. Saving Telegram
settings in the dashboard sends `SIGHUP` to the telegram worker (pid file under `data/`).

Starting LIVE trading from the dashboard arms `data/live_start_armed` (gitignored tree) for
`trader-service` only. A raw `systemctl start signalpilot-trader` without that arm file refuses
live mode (same CLI gate). Ordinary Stop (dashboard, Telegram, or `signalpilot-trader-ctl stop`) must not delete `data/live_start_armed`, so an already-armed unit can be started again. First-time LIVE still requires the dashboard or CLI arm if that file is absent. Use `signalpilot-trader-ctl` via sudoers for start/stop from the GUI user or the telegram worker. The GUI and telegram units must not set `NoNewPrivileges=true`; that flag blocks `sudo -n`. Both units set `SIGNALPILOT_TRADER_UNIT=signalpilot-trader.service`. Status uses unprivileged `systemctl is-active`, so a running trader is still visible if sudo fails. After changing the telegram unit, restart only `signalpilot-telegram.service`. The trader unit keeps `NoNewPrivileges=true`.

**Warning:** `configs/local.yaml` on a server may already be `mode: live`. Never
`systemctl enable signalpilot-trader` on deploy.

## Run (paper — default)

```bash
./run.sh
# or
.venv/bin/signalpilot gui
```

Dashboard: `http://127.0.0.1:8765/` (see README for SSH tunnel and Docker).

### Dashboard login (required)

- First visit redirects to `/login` until you set the **admin** password (min 8 characters, with confirm).
- Or from the shell: `signalpilot set-gui-password` (prompted; never pass the password on the command line).
- Forgotten password: run `set-gui-password` again on the server (overwrites the hash in `data/gui_auth.json`, mode `600`, gitignored).
- Optional: pre-set `SIGNALPILOT_GUI_PASSWORD_HASH` (scrypt string) for unattended installs.
- For HTTPS reverse proxies, set `SIGNALPILOT_GUI_HTTPS=1` (or rely on `X-Forwarded-Proto` from proxies listed in `SIGNALPILOT_GUI_TRUSTED_PROXIES`). Plain `http://127.0.0.1` never gets a `Secure` cookie (local operator access stays usable).
- Wider than loopback bind (`--host 0.0.0.0`) is opt-in only; login does not replace TLS, firewall rules, or SSH tunnels.

CLI dry paths:

```bash
.venv/bin/signalpilot signals list --help
.venv/bin/signalpilot paper --help
```

**Do not** use `live` without `--i-understand-the-risks` and owner approval.

## Test

```bash
.venv/bin/pytest -q
```

## Config

- Default config path per `load_config()` (see README / GUI).
- Mode: `paper` | `testnet` | `live`
- Exchange: `exchange.name` must be in `SUPPORTED_VENUES`
- KuCoin needs passphrase in env: `SIGNALPILOT_EXCHANGE_PASSPHRASE`

## Backups

Keep git bundles and worktree archives outside the repository (they may contain local config).

### Create a backup

```bash
git bundle create ../SignalPilot-backups/signalpilot-$(date +%Y%m%d-%H%M%S).bundle --all
tar -czf ../SignalPilot-backups/signalpilot-workdir-$(date +%Y%m%d-%H%M%S).tgz \
  --exclude=.venv --exclude=__pycache__ -C .. SignalPilot
```

### Restore from bundle

```bash
git clone /path/to/signalpilot-YYYYMMDD.bundle SignalPilot-restored
```

## Rollback branch

```bash
git checkout upgrade/exchanges-review   # or commit before upgrade
# restore worktree from tgz if needed
```

## SQLite

- Path configured in app config (typically beside data dir).
- Stop bot before copying DB file.
- `InstanceLock` prevents two processes on same DB.

## Incident: runaway or bad signals

1. GUI or CLI: stop / pause / kill switch.  
2. Confirm mode is `paper` if testing.  
3. Revoke exchange keys if live was enabled.  
4. Inspect `processed_signals` and `orders` tables (sqlite3) — no secrets in exports.

## Production (not ready)

Phase 0 readiness: **NOT production ready**. See `AUDIT_REPORT.md` and master prompt §22.

## Logs

- Configure via `logging_setup` / CLI.
- Do not paste logs containing env vars into tickets.

## Follow-the-API mode (opt-in)

Set `signals.follow_api: true` in YAML, or enable **Follow the API** on the dashboard Filters page. Default is off. When on, active/live MyTraderBot signals are executed without local extra entry filters (regime, reconcile hold, portfolio/symbol caps, age, automatic entry pauses). Paper or inactive API labels are still skipped. The operator kill switch and an emergency you turn on still block new entries. A running trader must be restarted once to pick up a YAML change.

API close, cancel, and manual-close events flatten the matching exchange position and cancel outstanding orders immediately on the poll/webhook path. Operators can also close one open position from the dashboard or Telegram (`/close`) after a confirm.

