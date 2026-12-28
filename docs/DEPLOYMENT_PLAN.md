# SignalPilot Atlas — Production Deployment Plan (77.223.214.166)

> Status: Ready for Ali's explicit approval. NO live deployment or service restart has been executed.

## Verified Target Facts (77.223.214.166)
- Deploy path: /opt/signalpilot (non-git tarball/rsync deployment, owner signalpilot:signalpilot, Python 3.13.5 venv).
- Systemd services: signalpilot.service (GUI), signalpilot-telegram.service, signalpilot-trader.service (all active/running).
- Pre-deploy verified backup already created: /opt/signalpilot/_deploy_backups/rc1_prep_20261228T072820Z.
- DB migration compatibility: Verified OK on temporary copy of production signalpilot.db (PRAGMA integrity_check=ok, 2 open positions preserved).

## Execution Steps (After Approval)
1. Confirm current open positions and resting SL/TP orders on KuCoin (server-side SL/TP orders stay active during brief restart).
2. Take a fresh final pre-switch SQLite .backup right before stopping services.
3. Sync RC1 files from SignalPilot-Atlas-RC1.zip (excluding .env, data/, .venv/, _deploy_backups/), chown signalpilot:signalpilot, update /opt/signalpilot/REVISION.
4. Upgrade filelock and dependencies in /opt/signalpilot/.venv using constraints.txt.
5. Restart signalpilot.service, signalpilot-telegram.service, signalpilot-trader.service.
6. Verify https://77.223.214.166/healthz (200), /system/troubleshooting (15 checks), and open position/SL-TP reconciliation.
