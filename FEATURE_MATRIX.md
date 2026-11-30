# Feature Gap Matrix

**Updated 2026-11-30.** Legend: **Yes** = implemented with tests; **Partial** = real code, not master-prompt complete; **No** = missing.

| Capability | Current | Required | Priority |
|------------|---------|----------|----------|
| MTB REST signal poll | Yes | Yes | — |
| MTB webhook HMAC + replay id | Partial | HMAC + sqlite replay on `webhook --config` | P1 |
| Signal vNext actions + revision | Partial | REDUCE/MOVE_STOP done; full schema | P1 |
| Signal queue / DLQ | Yes | Yes | — |
| Risk daily/weekly/DD/portfolio | Yes | Yes | — |
| UNKNOWN order global block | Partial | reconcile-then-clear | P2 |
| Order/position/signal state audit | Partial | order/position/signal invalid transition audit | P2 |
| Position Guardian | Partial | manual SL removal detect, SL repair, partial-fill sync | P2 |
| Emergency L1–L3 + actions | Partial | L3 policy/auth; L2 wired | P2 |
| KuCoin native | Partial | bullet WS client + reconnect (respx); UTA/classic; no live network WS | P1 |
| Regime | Partial | `GET /ext/market-regime` via poller | P3 |
| BACKTEST / SHADOW | Partial | `backtest.replay` paper path + shadow blocks | P4 |
| Mandatory §19 scenarios | Partial | **~38** named in TEST_REPORT; live fault matrix, multi-host HA open | P4 |
| Telegram | Partial | optional background poll in `start` + unit tests | P5 |
| GUI §15 pages | Partial | `/system/*` incl. queue, guardian, performance | P5 |
| Performance analytics | Partial | summary API only | P5 |
| Secrets at rest | Partial | documented `docs/SECRETS_AT_REST.md` | P1 |
| Multi-exchange portfolio | Partial | `PortfolioRiskRegistry`; same DB per venue label | P3 |
| Decimal all money paths | Partial | DB cols + sizing | P1–2 |

## Per-exchange (unchanged count: 12)

| Venue | Adapter | Notes |
|-------|---------|-------|
| kucoin | Native + CCXT | rate limit, caps table, WS helper, respx tests |
| bitunix | Native | spot + futures |
| others | CCXT | unchanged |
| paper | PaperBroker | default |