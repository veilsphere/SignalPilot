# Test Report

## Latest gate — 2026-11-30 (post guardian/reconcile deepening)

```
Command: .venv/bin/pytest -q --tb=no
Passed: 296 | Failed: 0 | Skipped: 0
Gate: PASS
```

Branch: `upgrade/mtb-execution-engine`

## Historical baselines

| Milestone | Passed |
|-----------|--------|
| Phase 0 | 227 |
| Phases 1–6 commit 1731888 | 243 |
| Gap closure 9fb6e62 | 257 |
| Deepening 755b442 | 270 |
| Fault matrix 51cbc4f | 289 |

## Mandatory §19 scenario tests (named)

### `tests/test_mandatory_scenarios.py`

01–07, **10**, **14**, **15** (`test_15_restart_reconcile_e2e` + row persistence), **27**, **34**, 21, 23, 24, 30, 31, 32, 33, 35, 36, `test_reconcile_unknown_resolves`, `test_emergency_trigger_idempotent`, `test_vnext_dispatch_pause`, `test_webhook_replay_header`

### `tests/test_exchange_fault_matrix.py`

08, 09, 11, 12, 13, 16, 17, 18, 19, 22, 25, 26, 28, 29, 37, 38, `test_portfolio_registry_snapshot`, `test_portfolio_registry_multi_venue_labels`

### Other

`tests/test_vnext_actions.py` (REDUCE, MOVE_STOP), `tests/test_kucoin_deep.py`, `tests/test_upgrade_phases.py`, `tests/test_telegram_bridge.py` (context + **manager pause/resume**)

## §19 notes

- **20** (daily loss): covered by **21** (`test_21_daily_loss_cap`) — not a separate named test by design.
- **34**: in-process `adapter_order_lock` serialization test; **not** multi-host HA (still out of scope).

## Still not covered (honest)

Live venue fault injection on all 12 adapters, true multi-process HA beyond file lock + adapter lock, cross-venue capital transfer, production Telegram long-poll loop in `cli start`, KuCoin private WS on real network, DB encryption/KMS.

## Phase template

After each phase, append gate command, pass/fail counts, and failed test names if any.