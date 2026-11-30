# Test Report

## Latest gate — 2026-11-30 (post `f711a33` deepening)

```
Command: .venv/bin/pytest -q --tb=no
Passed: 288 | Failed: 0 | Skipped: 0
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

## Mandatory §19 scenario tests (named)

### `tests/test_mandatory_scenarios.py`

01, 02, 03, 04, 05, 06, 07, 15, 21, 23, 24, 30, 31, 32, 33, 34, 35, 36, `test_reconcile_unknown_resolves`, `test_emergency_trigger_idempotent`, `test_vnext_dispatch_pause`, `test_webhook_replay_header`

### `tests/test_exchange_fault_matrix.py`

08, 09, 11, 12, 13, 16, 17, 18, 19, 22, 25, 26, 28, 29, 37, 38, `test_portfolio_registry_snapshot` (+ reuses ccxt timeout pattern for 08)

### Other

`tests/test_vnext_actions.py` (REDUCE, MOVE_STOP), `tests/test_kucoin_deep.py`, `tests/test_upgrade_phases.py`, `tests/test_telegram_bridge.py`

## Still not covered (honest)

§19 gaps without dedicated named tests include: **10** manual SL removal on exchange, **14** crash-before-persist, **15** full restart+E2E (partial DB persistence only), **20** duplicate of 21, **27** fill-during-cancel, **34** multi-process workers (locking only), **08–20** subsets: 10, 14, 15 E2E, 20, live venue fault injection. Multi-exchange capital transfer remains out of scope.

## Phase template

After each phase, append gate command, pass/fail counts, and failed test names if any.