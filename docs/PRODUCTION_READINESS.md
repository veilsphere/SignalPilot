# Production Readiness Checklist (Phase 6)

**Status as of 2026-11-30 (post dda8243 continuation):** **NOT** ready for live production.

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
| Emergency engine independent & tested | Partial (L2/L3; L3 auth per policy doc) |
| UNKNOWN blocks reconcile | Partial |
| Secrets protected | Partial (env/keyring; no KMS) |
| Paper/shadow evaluated | Partial (`backtest.replay`, ShadowExchangeWrapper) |
| LIVE requires explicit confirmation | Yes (CLI flag) |
| Telegram control in production loop | Partial (optional poll in `start`; needs token) |
| Regime from MTB API | Partial (`/ext/market-regime` when published) |

**pytest:** 304 passed (see `TEST_REPORT.md`).

**Explicitly not done:** multi-host HA, live adapter fault matrix, cross-venue capital, KuCoin live private WS, full §15 dashboard.