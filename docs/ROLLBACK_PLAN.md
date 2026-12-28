# SignalPilot Atlas — Full Production Rollback Plan (77.223.214.166)

- Verified Backup Directory: /opt/signalpilot/_deploy_backups/rc1_prep_20261228T072820Z (restore tested in isolated temp dir: PRAGMA integrity_check=ok, 2 open positions & 5 protective orders intact).
- Contents: source.tar.gz, prev_commit.txt, .env (0600), signalpilot.db (online SQLite backup), pip_freeze.txt, systemd/ (signalpilot.service, signalpilot-telegram.service, signalpilot-trader.service).

## Rollback Procedure
1. Stop services: sudo systemctl stop signalpilot-trader signalpilot-telegram signalpilot (KuCoin server-side SL/TP orders remain active).
2. Restore source from source.tar.gz into /opt/signalpilot (preserving data/ and .venv/).
3. Restore .env (chmod 600) and systemd unit files if changed, then systemctl daemon-reload.
4. Restore Python packages from pip_freeze.txt if needed.
5. SQLite DB Safety Rule: NEVER overwrite production signalpilot.db with an older backup without first checking new fills/events and reconciling with KuCoin.
6. Start signalpilot, signalpilot-telegram, signalpilot-trader and verify /healthz, logs, and exchange reconciliation.
