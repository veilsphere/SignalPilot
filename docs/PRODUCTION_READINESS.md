# Production Readiness Checklist (Phase 6)

**Status as of 2026-12-01 (capital hardening pass):** **NOT** ready for live production.

| Criterion (master prompt §22) | Status |
|------------------------------|--------|
| Duplicate signal → duplicate order prevented | Partial (queue + clientOrderId + crash adopt) |
| UNKNOWN order → no duplicate without reconcile | Partial (global block + `unknown_cleared` audit) |
| Trades outside risk policy blocked | Partial (portfolio cap helper, daily/weekly) |
| Every fill has protection status tracked | Partial (guardian + manual SL detect) |
| Restart preserves position management | Partial (reconcile + crash recovery) |
| Site outage does not drop protection | Partial |
| Size matches exchange rules | Partial (Decimal notional rollup; adapter precision) |
| No withdrawal access | Operator + config flag |
| Emergency engine independent & tested | Partial (L3 only if `auto_apply_l3`; L2 wired) |
| UNKNOWN blocks reconcile | Partial |
| Secrets protected | Partial (Fernet `.env` when key set; keyring; no KMS) |
| Paper/shadow evaluated | Partial (`backtest.replay`, ShadowExchangeWrapper; 12-venue shadow wrap) |
| Single-host instance lock | Partial (stale PID break; multi-host HA not proven) |
| LIVE requires explicit confirmation | Yes (CLI flag) |
| Telegram control in production loop | Partial (optional poll in `start`; needs token) |
| Regime from MTB API | Partial (`/ext/market-regime` when published) |

**pytest:** see `TEST_REPORT.md` (capital hardening adds `test_capital_hardening.py`).

**Explicitly not done:** multi-host HA, live adapter fault matrix on all venues, cross-venue capital, KuCoin **live** private WS session, KMS, full §15 dashboard UI polish (deferred).