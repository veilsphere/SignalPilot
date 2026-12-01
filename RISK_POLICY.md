# Risk Policy

**Status:** Documents **current** SignalPilot behavior + **target** policy from master prompt. Ambiguous settings → **PAPER** default.

## Objectives (priority order)

1. Capital protection  
2. Correctness  
3. Security  
4. Reliability  
5. Execution quality  

## Trading modes

| Mode | Real orders | Default |
|------|-------------|---------|
| paper | Never (PaperBroker) | **Yes** |
| testnet | Only if venue has verified distinct sandbox | No |
| live | Only with `--i-understand-the-risks` | No |

Target modes not yet implemented: `BACKTEST`, `SHADOW`.

## Current enforced limits (`RiskConfig` + `RiskGuard`)

- `max_concurrent_positions` (default 3)
- `max_positions_per_symbol` (default 1)
- `max_total_notional_usdt` (optional)
- `daily_loss_limit_pct` (default 3.0) → `on_daily_limit`: `stop_new` or `flatten`
- `max_drawdown_pct` (default 8.0) from equity high-water
- `cooldown_seconds_after_sl`
- Kill switch persisted in `risk_state` (manual, daily_loss, max_drawdown)

### Opt-in `signals.follow_api` (default off)

When an operator enables `signals.follow_api`, local extra entry gates are bypassed so every API-active/live signal can be executed: regime blocks, `block_entries_until_reconciled`, portfolio/symbol caps, signal age, and automatic entry pauses. API paper/inactive labels still must not go to the live exchange. A **manual** kill switch and an emergency the operator turns on still apply. PAPER/SHADOW/BACKTEST still cannot place or cancel real live orders. API or operator close still flatten and cancel on the exchange.

## Sizing (`SizingConfig`)

- Modes: `fixed_usdt`, `pct_equity`, `risk_pct`, `kelly_capped`
- Default: `risk_pct` 0.5% of equity (local per-trade ceiling when `signals.follow_api` is on)
- Uses signal `account_risk_pct` / `account_risk_frac` when present and consistent; stop
  distance from `initial_sl` or `sl`. Optional `position_notional_pct` caps notional down
  only (follow_api). `rank` is queue/poll priority only — never a size multiplier.
- follow_api clamp order: API risk → `min(max_risk_pct, sizing.risk_pct)` → risk/stop
  notional → `position_notional_pct` cap → portfolio open-risk cap → margin/minimum checks.
- Step rounding: **Decimal** floor to exchange step (`risk/sizing.py`)

## Open risk book

In-memory ledger tracks open risk per signal; caps total open risk vs equity when `max_total_notional_usdt` / portfolio rules apply in guard.

## Target paper defaults (master prompt — for Phase 1+ config)

```yaml
risk:
  risk_per_trade_pct: 0.5
  max_portfolio_risk_pct: 2.0
  max_daily_loss_pct: 2.0
  max_weekly_loss_pct: 5.0
  max_drawdown_pct: 8.0
  max_open_positions: 4
  max_leverage: 3
  max_consecutive_losses: 3
  futures_margin_mode: isolated
  martingale_enabled: false
  unlimited_dca_enabled: false
```

**Gap:** weekly loss, consecutive losses, martingale/DCA flags, explicit portfolio risk % — not all wired in code today.

## Stop-loss and protection policy (target)

- Prefer exchange-native protective orders when `attached_sl_tp` capability is true.
- On SL placement failure: mark **UNPROTECTED**, stop new entries, alert (Phase 2+).
- Never remove SL without replacement when position size > 0.
- Do not move SL in risk-increasing direction without explicit approved policy.

## Emergency (target — not implemented)

- LEVEL_1: no new entries  
- LEVEL_2: cancel pending **entry** orders only  
- LEVEL_3: pre-authorized reduction/close  
- Never use venue “cancel all” if it would remove protective orders.

## LIVE enablement (production)

Requires: owner confirmation, completed fault tests, secrets hardened, emergency engine tested, independent enablement — **not met** as of Phase 0.