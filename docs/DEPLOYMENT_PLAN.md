# SignalPilot Atlas — Production Deployment Plan (77.223.214.166)

> Prepared for operator approval. NO deployment has been executed yet.

1. Verify open positions and systemd status (signalpilot-gui, signalpilot-trader, signalpilot-telegram) on 77.223.214.166 (89.117.30.3 untouched).
2. Create timestamped backup in /opt/signalpilot/_deploy_backups/<TS>/: prev_commit.txt, .env, local.yaml, pip_freeze.txt, and sqlite3 .backup of signalpilot.db.
3. Fetch & checkout rc/atlas-v1, install with pip install -c constraints.txt -e .[gui,exchange].
4. Run DB migration smoke test against a temporary copy of the backed-up SQLite DB.
5. Restart systemd services: sudo systemctl restart signalpilot-gui signalpilot-telegram signalpilot-trader.
6. Verify https://77.223.214.166/healthz (200), /system/troubleshooting (15 checks), open positions, and protective SL/TP orders.
