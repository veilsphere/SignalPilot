# Test Report

## Phase 0 baseline

| Field | Value |
|-------|--------|
| Date | 2026-11-30 |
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

## Gap closure — 2026-11-30

```
Command: .venv/bin/pytest -q --tb=no
Passed: 257 | Failed: 0 | Skipped: 0
Gate: PASS
```

## Deepening pass — 2026-11-30 (post-9fb6e62)

```
Command: .venv/bin/pytest -q --tb=no
Passed: 270 | Failed: 0 | Skipped: 0
Gate: PASS
```

### §19 scenarios now named in tests

`test_mandatory_scenarios.py`: 01, 02, 03, 04, 05, 06, 07, 15, 21, 23, 24, 30, 31, 32, 33, 34, 35, 36, `test_reconcile_unknown_resolves`, emergency idempotent, vnext pause, webhook replay.

`test_vnext_actions.py`: REDUCE, MOVE_STOP.

`test_kucoin_deep.py`: account classic, hedge UNSUPPORTED, bullet-private.

Still missing (explicit): 08–20 exchange fault matrix, 22 MTB outage automation, 25–29 venue edges, 37 funding errors, 38 market halt.
```

New tests: `tests/test_upgrade_phases.py` (queue, KuCoin sign/HTTP, emergency, regime, shadow, backtest, reconcile gate, feedback, webhook replay).

### Coverage by area (test modules)

- Config / env: `test_config_defaults`, `test_envfile`
- MTB: `test_mtb_client`, `test_mtb_api_v2`, `test_mtb_updated_since_and_partial`, `test_normalize`, `test_filters`, `test_poller`, `test_webhook`
- Execution: `test_execution_paper`, `test_paper_broker`, `test_kill_switch`, `test_risk_sizing`
- Exchange: `test_capabilities`, `test_ccxt_adapter`, `test_bitunix`, `test_bitunix_futures`, venue tests (lbank, mexc, toobit, weex, xt)
- Safety: `test_live_gate`, `test_locking`, `test_redaction`, `test_no_strategy_modules`
- GUI: `test_gui`, `test_gui_i18n`

### Mandatory scenarios covered (`tests/test_mandatory_scenarios.py`)

`test_01_duplicate_signal_queue`, `test_03_expired_signal`, `test_04_invalid_signature`, `test_06_unknown_blocks_reentry`, `test_21_daily_loss_cap`, `test_23_site_outage_manage_existing`, `test_24_regime_crisis`, `test_30_live_gate_cli`, `test_31_emergency_l2_skips_protective`, `test_33_vnext_revision_conflict`, `test_35_shadow_zero_orders`, `test_emergency_trigger_idempotent`, `test_vnext_dispatch_pause`, `test_webhook_replay_header`, plus `tests/test_upgrade_phases.py`.

### Still not covered (examples)

02 contradictory simultaneous, 05 entry range, 07 partial fill guardian, 08–20 exchange fault matrix, 22 MTB outage automated, 25–29 venue edge cases, 32 SL failure E2E, 34 concurrent workers, 36–38 depeg/halt/funding — remain Partial in FEATURE_MATRIX.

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