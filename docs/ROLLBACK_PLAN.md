# SignalPilot Atlas — Full Production Rollback Plan (77.223.214.166)

Execute using pre-deploy backup directory $BDIR (/opt/signalpilot/_deploy_backups/<TS>):
1. Stop services: sudo systemctl stop signalpilot-trader signalpilot-telegram signalpilot-gui (resting exchange SL/TP orders remain active).
2. Restore source revision: git -C /opt/signalpilot checkout $(cat $BDIR/prev_commit.txt).
3. Restore Python dependencies: /opt/signalpilot/.venv/bin/pip install -r $BDIR/pip_freeze.txt.
4. Restore config & secrets: cp -a $BDIR/.env /opt/signalpilot/.env && chmod 600 /opt/signalpilot/.env (and local.yaml if present).
5. Restore SQLite DB (only if no new live fills occurred post-deploy): move failed DB aside, remove -wal/-shm, cp -a $BDIR/signalpilot.db /opt/signalpilot/data/signalpilot.db.
6. Start services and verify /healthz, journalctl logs, and exchange position reconciliation.
