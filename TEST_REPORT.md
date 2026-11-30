# Test Report

## Latest gate — 2026-11-30 (bug hunt after 4e93fed)

```
Command: .venv/bin/pytest -q --tb=no
Passed: 308 | Failed: 0 | Skipped: 0
Gate: PASS
```

Branch: `upgrade/mtb-execution-engine`

## Bug hunt fixes (`tests/test_bug_hunt_4e93fed.py`)

| Bug | Fix |
|-----|-----|
| UNKNOWN reconcile mapped `canceled` → `FILLED` | `_map_exchange_status_to_order_state` + store canonical `OrderState` |
| Crash recovery mis-tagged leg when signal id contained `sl` | `infer_leg_from_client_order_id()` regex |
| Telegram poll shared main-thread sqlite `conn` | Per-poll connection in `cli start` context provider |
| `/resume` when kill switch on could error in poll loop | `resume()` returns bool; poll catches command errors |
| Manual SL detect missed `filled` terminal SL rows | Added `filled` to terminal set |

Open (not bugs / by design): global UNKNOWN blocks all entries; shadow mode still constructs read adapter with operator keys.

## New in dda8243 pass (`tests/test_continue_dda8243.py`)

Telegram poll (mock transport), MTB regime feed + poller hook, paper replay harness, signal transition validation, UNKNOWN cleared audit, KuCoin WS dedupe reset on reconnect, portfolio notional cap.

## Historical baselines

| Milestone | Passed |
|-----------|--------|
| Phase 0 | 227 |
| Fault matrix 51cbc4f | 289 |
| Guardian deepening dda8243 | 296 |

## Mandatory §19 scenario tests (named)

Unchanged list from prior pass (01–07, 10, 14, 15, 27, 34, …) — see `tests/test_mandatory_scenarios.py` and `tests/test_exchange_fault_matrix.py`.

## Still not covered (honest)

Multi-host HA, live fault injection on all 12 adapters, KuCoin **live** private WS network, KMS/DB encryption, cross-venue capital transfer, full production Telegram without operator token config, master prompt §22 sign-off.

## Phase template

After each phase, append gate command, pass/fail counts, and failed test names if any.