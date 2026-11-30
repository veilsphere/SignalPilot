# Test Report

## Phase 0 baseline

| Field | Value |
|-------|--------|
| Date | 2025-11-30 |
| Branch | `upgrade/mtb-execution-engine` |
| Command | `.venv/bin/pytest -q --tb=no` |
| Python | 3.14 (local `.venv`) |
| Result | **PASS** |
| Passed | **227** |
| Failed | **0** |
| Skipped | **0** |
| Warnings | 1 (StarletteDeprecationWarning: httpx vs httpx2 in TestClient) |

### Phase 0 critical gate

Existing suite must pass before Phase 1 → **PASSED**.

## Phases 1–6 — 2026-11-30

```
Command: .venv/bin/pytest -q --tb=short
Result: PASS
Passed: 243 | Failed: 0 | Skipped: 0
Gate: PASS — no stop between phases
```

New tests: `tests/test_upgrade_phases.py` (queue, KuCoin sign/HTTP, emergency, regime, shadow, backtest, reconcile gate, feedback, webhook replay).

### Coverage by area (test modules)

- Config / env: `test_config_defaults`, `test_envfile`
- MTB: `test_mtb_client`, `test_mtb_api_v2`, `test_mtb_updated_since_and_partial`, `test_normalize`, `test_filters`, `test_poller`, `test_webhook`
- Execution: `test_execution_paper`, `test_paper_broker`, `test_kill_switch`, `test_risk_sizing`
- Exchange: `test_capabilities`, `test_ccxt_adapter`, `test_bitunix`, `test_bitunix_futures`, venue tests (lbank, mexc, toobit, weex, xt)
- Safety: `test_live_gate`, `test_locking`, `test_redaction`, `test_no_strategy_modules`
- GUI: `test_gui`, `test_gui_i18n`

### Not yet covered (master prompt §19)

Duplicate contradictory signals, timeout-after-accept, WS disconnect, DB failure mid-order, concurrent workers, market regime CRISIS, emergency levels, SHADOW/LIVE technical isolation (beyond live CLI flag), stablecoin depeg, and most fault-injection scenarios — track in Phase 4.

### Phase 1+ template

After each phase, append:

```
## Phase N — <date>
Command:
Result: pass / fail
Passed / Failed / Skipped:
Failed tests (names):
Gate: pass / STOP
```