# Test Report

## Latest gate — 2026-12-02 (order audit logs + lighter KuCoin usage)

```
Command: .venv/bin/pytest -q --tb=short
Passed: 706 | Failed: 0 | Skipped: 0
Gate: PASS (independently re-run after review)
```

**Scope:** Durable `exchange_order_events` plus operator-audit mirrors for place/cancel/close
/reject/skip; structured KuCoin code, message, and request id from the response already
received (no extra REST probes). HTTP 429 honors Retry-After (cap 30s) and re-signs each
retry; definite rejects skip clientOrderId reconcile; account-overview is coalesced for
~3s; leverage/margin POSTs are cached per symbol; order GET retries are `(0.0, 0.5s)`.
Rate limiter stays 10/s spot and 5/s futures, with a 0.1s private min interval and 429
pause. Not claimed production-ready.

## Latest gate — 2026-12-02 (MyTraderBot API v2.2.0 capital / sizing fields)

```
Command: .venv/bin/pytest -q --tb=short
Passed: 687 | Failed: 0 | Skipped: 0
Gate: PASS (independently re-run after review)
```

**Scope:** normalize v2.2 fields, follow_api per-trade clamp via `sizing.risk_pct`,
`position_notional_pct` notional cap, rank-based poll/queue ordering, signals UI i18n.
Incoming `account_risk_frac` values that look like percentage points (>= 0.1, e.g. 0.75)
are ignored; a valid `account_risk_pct` is kept and its derived fraction is stored even
when that fraction is >= 0.1 (15% → 0.15).

## Latest gate — 2026-12-01 (KuCoin USDT-M futures guards)

```
Command: .venv/bin/pytest -q --tb=no
Passed: 660 | Failed: 0 | Skipped: 0
Gate: PASS
```

**Scope:** Native KuCoin futures sizing (base↔lots), `reduceOnly` / isolated defaults, position-mode fail-closed on `connect()`, `availableBalance` equity, Flex Transfer helper (mocked). Not production-ready for live KuCoin futures until operator wallet/mode checks on real keys.

## Latest gate — 2026-12-01 (ChatGPT visual pass)

```
Command: .venv/bin/pytest -q --tb=no
Passed: 371 | Failed: 0 | Skipped: 0
Gate: PASS
```

**Visual:** adapted `chatgpt-dashboard-redesign/signalpilot-ui/static/app.css` patterns into `style.css` + shell sidebar; existing routes/i18n retained.

**Deferred:** separate operator HTMX poll fragment (mockup README); full 18-page pixel parity.

## Latest gate — 2026-12-01 (amateur dashboard UX)

```
Command: .venv/bin/pytest -q --tb=no
Passed: 371 | Failed: 0 | Skipped: 0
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

## Amateur dashboard UX (2026-12-01)

| P0 | Done |
|----|------|
| `/system/positions` 500 | `_system_template` regression test |
| Overview balance/conn/results | `overview_data.py`, cached probe 60s |
| KuCoin setup warning | Quiet `tip-banner`, no `caps.notes` banner |
| Page intros + logs | `intro_*` keys, `.log-view` styling |

**Deferred:** ChatGPT visual mockups in `SignalPilot-backups/chatgpt-dashboard-redesign/` when available.

## UI/UX pass (2026-12-01)

| Item | Coverage |
|------|----------|
| Operator bar + nav | `test_gui_ui_pass.py`, system route smoke |
| Emergency confirm (GUI + TG) | L2/L3 phrases; Telegram 30s confirm + idempotent L2 |
| i18n | New keys in all locales; fa partial terminology |
| No LIVE in header | `test_operator_bar_present_no_live_toggle` |

**Deferred:** full ChatGPT mock pixel polish, self-hosted Inter/Vazirmatn fonts, per-venue emergency progress UI (needs live worker IPC).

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