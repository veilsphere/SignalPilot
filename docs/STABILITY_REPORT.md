# SignalPilot Atlas — Isolated Paper Stability Soak Report

## Test Configuration
- **Mode**: Strictly isolated Paper mode (null keyring, temp SQLite DB, zero real exchange orders).
- **Script**: `scripts/paper_soak_test.py` (reusable for 24h soak via `--duration 86400`).
- **Executed Window**: 2026-12-28T07:05:50Z to 2026-12-28T07:10:51Z (**300.0 seconds / 5.0 minutes**).

## Measured Results
- **Polling & DB Cycles**: 178
- **Total Authenticated HTTP Requests**: 1958
- **HTTP Errors**: 0
- **SQLite Lock / Busy Errors**: 0
- **Mid-Soak Server Restart & Reconnect**: PASS
- **Duplicate Positions Detected**: 0 (open positions after 178 idempotent cycles across 10 IDs: 10)
- **RSS Memory**: Start 83.2 MB -> Peak 83.2 MB -> End 81.19 MB (flat, zero leak)
- **SQLite DB Size**: 0.0 KB -> 156.0 KB

## Full 24-Hour Soak Command
```bash
PYTHONPATH=. /home/admin/Documents/SignalPilot/.venv/bin/python scripts/paper_soak_test.py --duration 86400 --port 18766 --out /tmp/sp_soak_24h.json
```

> **Honest Scope Note**: Verified with a real 5-minute (300s) sustained soak run. A full 24-hour continuous run has not yet been executed.
