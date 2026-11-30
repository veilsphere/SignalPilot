# Feature Gap Matrix

Legend: **Yes** = implemented & tested in repo; **Partial** = exists but incomplete vs master prompt; **No** = missing; **N/A** = out of scope (strategy/backtest).

| Capability | Current | Required (master prompt) | Priority |
|------------|---------|--------------------------|----------|
| MTB REST signal poll | Yes | Yes | — |
| MTB webhook HMAC | Yes | Yes + idempotency/DLQ | P1 |
| Signal schema v2 normalize | Partial | Full action/revision schema | P1 |
| Signal expiration / priority | Partial | Yes | P1 |
| Durable signal queue | No | Yes | P1 |
| Strategy/symbol whitelist | Yes (filters) | Yes | — |
| Risk: per-trade sizing | Yes | Yes + volatility/regime | P1 |
| Risk: daily/weekly loss, drawdown | Partial (daily, DD) | Yes | P1 |
| Risk: max portfolio risk | Partial (open-risk book) | Yes | P1 |
| Kill switch / pause | Yes | Yes | — |
| Execution: limit/market entry | Yes | + zones, ladder, TWAP | P2 |
| Client order ID + DB intent | Yes | Yes | — |
| UNKNOWN order handling | Partial | Full block on duplicate | P2 |
| Order state machine | Partial (strings) | Formal enum + audit | P2 |
| Position state machine | Partial | Formal enum + audit | P2 |
| Multi-TP, SL, breakeven | Partial | Position Guardian scope | P2 |
| Exchange-native SL/TP | Partial (adapter hooks) | Venue-complete | P2 |
| Reconcile on restart | Partial | Block entries until OK | P2 |
| Emergency engine (L1–L3) | No | Yes | P3 |
| Market regime integration | No | Yes | P3 |
| KuCoin native adapter | No (CCXT) | Yes (primary) | P1 |
| Multi-exchange same process | No (one venue/config) | Portfolio risk across venues | P3 |
| BACKTEST mode | No | Yes | P4 |
| SHADOW mode | No | Yes | P4 |
| PAPER mode | Yes | Yes | — |
| LIVE gating | Yes | + admin + tests | P5 |
| Admin dashboard pages | Partial (GUI) | Full page list | P5 |
| Telegram commands | Partial (`notify/telegram`) | Full command set | P5 |
| Performance analytics API | No | Yes | P5 |
| AI layer | No | Advisory only | P6 |
| Decimal for all money | Partial | Yes | P1–2 |
| Secrets encrypted at rest | Partial | Yes | P1 |
| Mandatory fault test matrix (38) | Partial (~15% estimated) | 38 scenarios | P4–6 |

## Per-exchange support (execution path)

| Venue | Adapter | Spot | USDT swap | Sandbox | Notes |
|-------|---------|------|-----------|---------|-------|
| kucoin | CCXT | Yes | Yes | Claimed | Primary upgrade target; passphrase |
| binance | CCXT | Yes | Yes | Yes | |
| bybit | CCXT | Yes | Yes | Yes | |
| okx | CCXT | Yes | Yes | Yes | Passphrase |
| bitget | CCXT | Yes | Yes | Yes | Passphrase |
| gate | CCXT | Yes | Yes | Yes | |
| lbank | CCXT | Yes | No | No | Institutional-only retail note in caps |
| toobit | CCXT | Yes | Yes | No | |
| bitunix | Native | Yes | Yes | No | Dedicated tests |
| mexc | CCXT | Yes | Yes | No | |
| xt | CCXT | Yes | Yes | No | |
| weex | CCXT | Yes | Yes | No | Testnet refused (URLs = prod) |
| paper | PaperBroker | Sim | Sim | N/A | Default mode |