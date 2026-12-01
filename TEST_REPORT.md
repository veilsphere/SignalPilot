# Test Report

## Latest gate — 2026-12-01 (Phase A + B after 924155f)

```
Command: .venv/bin/pytest -q --tb=no
Passed: 327 | Failed: 0 | Skipped: 0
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

## Still remaining (honest)

Live fault injection on all adapters, multi-host HA, KuCoin **live** private WS, KMS/DB encryption, cross-venue capital transfer, master §22 sign-off, full user-panel UI (next handoff).

## Historical

308 @ 924155f; 296 @ dda8243; 289 @ 51cbc4f.