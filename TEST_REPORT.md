# Test Report

## Latest gate — 2026-12-01 (capital hardening)

```
Command: .venv/bin/pytest -q --tb=no
Passed: 356 | Failed: 0 | Skipped: 0
Gate: PASS
```

Branch: `upgrade/mtb-execution-engine`

## Phase A (implementable gaps)

| Item | Status |
|------|--------|
| Dashboard §15 | `/system/unknown`, `/system/transitions` + existing `/system/*` smoke test |
| Analytics | `GET /api/analytics/portfolio` (multi-venue labels, same DB) |
| Portfolio registry | `refresh_labels()`, tests |
| KuCoin WS | `normalize_order_event`, `ws_events_handled` counter |
| Mode safety | Paper factory for all 12 venues; backtest/shadow tests |
| Position transitions | Terminal states in `_POSITION_ALLOWED` |

## Phase B (bugs fixed)

| Bug | Fix |
|-----|-----|
| L3 reduced positions when `auto_apply_l3=false` | Gate in `EmergencyEngine.apply_actions` + audit |
| SHADOW `adapter.exchange.create_order` bypass | `_ShadowCcxtGuard` |
| Invalid `CLOSED→OPEN` position transition silent | Empty terminal set for `closed` state |
| (Prior 924155f) UNKNOWN/crash/telegram | See prior bug-hunt table |

## Capital hardening (2026-12-01)

| Item | Coverage |
|------|----------|
| Fernet `.env` encrypt/decrypt | `test_capital_hardening.py` |
| Stale instance PID | `test_stale_pid_allows_acquire_after_crash` |
| Shadow 12 venues (incl. no-sandbox) | `test_shadow_factory_wraps_every_venue` + factory fix |
| L3 Decimal reduce | `test_l3_partial_reduction_decimal` |
| KuCoin WS disconnect reconcile | `test_kucoin_ws_disconnect_invokes_reconcile` |

## Still remaining (honest)

Live fault injection on all adapters, multi-host HA, KuCoin **live** private WS, KMS, cross-venue capital transfer, master §22 sign-off, full user-panel UI (next handoff).

## Historical

308 @ 924155f; 296 @ dda8243; 289 @ 51cbc4f.