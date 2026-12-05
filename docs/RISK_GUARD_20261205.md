# Risk Guard — 2026-12-05

Defense-in-depth after MTB strategy **#154 (k5)** flooded Ali's live SignalPilot
worker on 2026-12-04. MTB is adding a server-side Guardian separately; this layer
binds inside SignalPilot even when `signals.follow_api: true`.

## 1. Forensics (read-only)

### Where the live bot runs

| Item | Value |
|------|--------|
| Host | `signalpilot-vps` (`flaky-year`) via `~/.ssh/config` |
| Install | `/opt/signalpilot` (see `RUNBOOK.md`, `install_server.sh`) |
| Units | `signalpilot-trader.service` + `signalpilot.service` (**active**) |
| DB | `/opt/signalpilot/data/signalpilot.db` (~12 MB) |
| Config | `/opt/signalpilot/configs/local.yaml` (`mode: live`, KuCoin `usdt_swap`, leverage 3) |
| Revision at forensics | `906bc4b84a5f` on `fix/entries-and-trade-alerts` |

Local `data/signalpilot.db` is stale; forensics used a **read-only copy** of the
server DB (`scp` → `/tmp/signalpilot-live-readonly.db`). No orders were placed,
modified, or cancelled. The live trader was **not** restarted.

### Live config that allowed the storm

- `signals.follow_api: true` — previously **bypassed** strategy allow/deny lists
- `signals.strategy_deny: []` / `strategy_ids: []` — every active MTB signal allowed
- `risk.max_concurrent_positions: 10`
- Sizing: `sizing.mode: risk_pct` (env `SIGNALPILOT_*_RISK_PCT`, default ~1%; MTB
  `account_risk_pct` used under follow_api — **#154 sent 2.0%**)
- Why 19 positions could open: follow_api + empty allowlist + concurrency 10 +
  no per-strategy / hourly / correlation / SL-distance portfolio caps

### Bot-recorded trades Dec 1–5 (SignalPilot KuCoin book)

SignalPilot's SQLite does not store realized USDT PnL per row. Numbers below are
reconstructed from `exchange_order_events` fills + signal SL levels +
`risk_audit` close reasons.

**Bot equity watermark in `risk_state`:** ~**$55.44** USDT (what the worker
observed). Operator-reported exchange balance move **$1100 → $990 (−$110)** is
noted separately; the KuCoin futures book this worker sized against was far
smaller, so reconstructed bot PnL is also small.

#### Strategy #154 (k5) — Dec 4–5 entries

18 entered signals tagged `strategy_id=154` / `k5@1.0.3`. Ten closed via SL the
same evening (reconstructed fill→SL PnL ≈ **−$0.68** on this book). Several
stops were 8–13% from entry (price %), matching the “−7% to −17%” description
of the stop distance, not of account equity.

| signal | symbol | entry≈ | exit≈ (SL) | qty | notional USDT | PnL≈ | via |
|--------|--------|--------|------------|-----|---------------|------|-----|
| 2d938db6 | CRV | 0.1467 | 0.1306 | 16 | 2.35 | −0.26 | sl |
| 5493c0b2 | STX | 0.2216 | 0.2031 | 2 | 0.44 | −0.04 | sl |
| 65adb665 | RUNE | 0.475 | 0.4341 | 0.2 | 0.10 | −0.01 | sl |
| 9f38d831 | SKY | 0.04335 | 0.04218 | 200 | 8.67 | −0.23 | sl |
| a58b0aaf | FIL | 0.4564 | 0.4085 | 0.2 | 0.09 | −0.01 | sl |
| fa57f0a4 | IMX | 0.0799 | 0.0753 | 2 | 0.16 | −0.01 | sl |
| 11a475ef | ICP | 1.683 | 1.5419 | 0.01 | 0.02 | −0.00 | sl |
| 2a09509c | PYTH | 0.03726 | 0.03722 | 280 | 10.43 | −0.01 | sl |
| 60ef9cd1 | QNT | 112.23 | 111.84 | 0.1 | 11.22 | −0.04 | sl |
| 6305b3d1 | ETHFI | 0.3537 | 0.3510 | 26 | 9.20 | −0.07 | sl |

Other Dec 1–5 closes (147/151/138/157) add roughly another **−$1.2** of
reconstructed SL PnL; TP/manual closes often lack exit prices in the event log.

**Total reconstructed realized PnL (bot book, Dec 1–5): ≈ −$1.9 USDT.**  
**Operator-reported real-account drawdown: ≈ −$110 USDT ($1100 → $990).**

### Open positions at forensics time (8)

| signal | symbol | strategy | qty | entry | notional USDT |
|--------|--------|----------|-----|-------|---------------|
| 155007bb | ALGO/USDT | 147 | 20 | 0.10488 | 2.10 |
| 2de91495 | NEAR/USDT | 147 | 0.5 | 3.26 | 1.63 |
| 15439450 | XRP/USDT | **154** | 10 | 0.68735 | 6.87 |
| 97407b9d | ADA/USDT | **154** | 10 | 0.1162 | 1.16 |
| 42ecdd48 | OP/USDT | **154** | 1 | 0.0605 | 0.06 |
| bdba1963 | THETA/USDT | **154** | 0.1 | 0.1062 | 0.01 |
| 017ecfa8 | ICP/USDT | **154** | 0.01 | 1.475 | 0.01 |
| b2e4caa3 | LDO/USDT | **154** | 0.1 | 0.1851 | 0.02 |

**Open count: 8 · exposure ≈ $11.87 USDT** (5 of 8 are leftover #154).

## 2. Design (fail-closed)

| Guard | Default | Behavior |
|-------|---------|----------|
| Strategy deny / allowlist | deny `154`; empty allowlist = all except deny | Binding under `follow_api` |
| MTB Guardian / channel | honor `guardian_status` / paused channel when present | Filter reject |
| Risk sizing | `balance × risk% / SL distance` (existing); default risk **1%** | Unchanged math |
| Max SL distance | **6%** (`safety.stop_distance_max_pct` + portfolio check) | Reject |
| Max open positions | **5** | Reject |
| Max per strategy | **2** | Reject |
| Max new entries / hour | **2** | Reject |
| Correlated alt cluster | **2** per BTC-beta cluster | Reject |
| Daily loss | **−3%** of start-of-day equity (realized + unrealized) | Pause until next **UTC** day (`on_daily_limit: stop_new`) |
| Max drawdown | **−10%** from peak | Kill; **manual** `reset_kill` |
| Losing streak | **3** consecutive SL closes | Pause **12h** |
| Paper / dry-run | unchanged | Guards still apply |

Code: `signalpilot/risk/portfolio_guards.py`, `signalpilot/risk/mtb_status.py`,
wired through `RiskGuard` + `ExecutionManager` + `signals.filters`.

## 3. Replay result (Dec 4 #154 sequence)

`tests/test_portfolio_guards.py`:

- Default deny **#154** → **0** accepted.
- Caps-only replay (deny cleared, SL>6% rejected, hourly/streak/daily caps):
  **accepted ≤ 5**, **day loss ≤ 3%** of $1100 starting equity.

## 4. Deploy to the live bot (Ali approves)

Do **not** restart the trader until Ali says so.

```bash
# From a clean checkout of feature/risk-guard-20261205 (or merged main):
scripts/deploy.sh signalpilot-vps
# Review /opt/signalpilot/REVISION, GUI health — trader left running by default.

# Edit server config (preserves .env / data):
#   strategy_deny must include "154" (or set strategy_ids allowlist)
#   risk.max_concurrent_positions: 5
#   risk.max_positions_per_strategy: 2
#   risk.max_entries_per_hour: 2
#   risk.max_correlated_alts: 2
#   risk.max_drawdown_pct: 10
#   risk.max_stop_distance_pct: 6
#   safety.stop_distance_max_pct: 6
#   follow_api may stay true — strategy/portfolio guards now bind anyway

# Only when Ali approves loading the new worker:
scripts/deploy.sh signalpilot-vps --restart-trader
# or: sudo systemctl restart signalpilot-trader.service

# After restart: confirm entry gate / risk_audit shows portfolio rejects,
# and that #154 signals are strategy_denied.
```

Manual kill reset after a drawdown kill: dashboard / risk reset (existing
`RiskGuard.reset_kill`), which also clears soft entry pauses.

## 5. Verify locally

```bash
.venv/bin/pytest -q
.venv/bin/ruff check signalpilot/risk tests/test_portfolio_guards.py
```
