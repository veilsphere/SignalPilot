# Operator Runbook

## Install

```bash
cd /home/admin/Documents/SignalPilot
python3 -m venv .venv
.venv/bin/pip install -e ".[dev,exchange,gui]"
```

Copy `.env.example` → `.env` (never commit). Set permissions `chmod 600 .env`.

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
- For HTTPS reverse proxies, set `SIGNALPILOT_GUI_HTTPS=1` so the session cookie is `Secure`.
- **Public bind without login is not supported.** Login does not replace TLS, firewall rules, or SSH tunnels.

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

## Backups (already created for this upgrade)

- Git bundle: `/home/admin/Documents/SignalPilot-backups/signalpilot-20261130-164901.bundle`
- Worktree archive: `/home/admin/Documents/SignalPilot-backups/signalpilot-workdir-20261130-164901.tgz`

### Create new backup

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