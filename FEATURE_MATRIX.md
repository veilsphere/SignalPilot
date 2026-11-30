# Feature Gap Matrix

**Updated 2026-11-30.** Legend: **Yes** = implemented with tests; **Partial** = real code, not master-prompt complete; **No** = missing.

| Capability | Current | Required | Priority |
|------------|---------|----------|----------|
| MTB REST signal poll | Yes | Yes | — |
| MTB webhook HMAC + replay id | Partial | idempotency/DLQ | P1 |
| Signal vNext actions + revision | Partial | REDUCE/MOVE_STOP done; full schema | P1 |
| Signal queue / DLQ | Yes | Yes | — |
| Risk daily/weekly/DD/portfolio | Yes | Yes | — |
| UNKNOWN order global block | Partial | reconcile-then-clear | P2 |
| Order/position/signal state audit | Partial | all transitions validated | P2 |
| Position Guardian | Partial | SL repair, partial-fill sync | P2 |
| Emergency L1–L3 + actions | Partial | L3 policy/auth; L2 wired | P2 |
| KuCoin native | Partial | classic/UTA detect, bullet-private, rate limit; no live WS | P1 |
| Regime | Partial | MTB feed wire | P3 |
| BACKTEST / SHADOW | Partial | replay harness thin | P4 |
| Mandatory §19 scenarios | Partial | **27+** named (see TEST_REPORT); 08–20,25–29,37–38 open | P4 |
| Telegram | Partial | commands listed; bot wire to manager | P5 |
| GUI §15 pages | Partial | `/system/*` + analytics API | P5 |
| Performance analytics | Partial | summary API only | P5 |
| Secrets at rest | Partial | documented `docs/SECRETS_AT_REST.md` | P1 |
| Multi-exchange portfolio | No | cross-venue risk | P3 |
| Decimal all money paths | Partial | DB cols + sizing | P1–2 |

## Per-exchange (unchanged count: 12)

| Venue | Adapter | Notes |
|-------|---------|-------|
| kucoin | Native + CCXT | rate limit, caps table, WS helper, respx tests |
| bitunix | Native | spot + futures |
| others | CCXT | unchanged |
| paper | PaperBroker | default |