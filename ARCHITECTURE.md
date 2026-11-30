# SignalPilot / MyTraderBot Execution Engine — Architecture

**Branch:** `upgrade/mtb-execution-engine`  
**Phase:** 0 audit (no production code changes in this commit)

## Purpose

SignalPilot is an **execution-only** Python service: it ingests signals from [MyTraderBot](https://mytraderbot.online) (REST poll + optional local webhook), applies filters and risk limits, and places/manages orders on a user-selected exchange. It is **not** a strategy backtester, optimizer, or indicator engine (enforced by `tests/test_no_strategy_modules.py`).

## Technology stack

| Layer | Choice |
|--------|--------|
| Language | Python ≥3.11 (CI/dev on 3.14 in local `.venv`) |
| Config | YAML + Pydantic v2 (`extra=forbid`) |
| CLI | Typer (`signalpilot.cli`) |
| Dashboard | FastAPI + Jinja2 (`signalpilot/gui/`) |
| HTTP (MTB) | httpx + token-bucket rate limit |
| Exchange access | CCXT (optional extra) + native REST (Bitunix) + `PaperBroker` |
| Persistence | SQLite (`signalpilot/storage/db.py`) |
| Concurrency | `filelock` single-instance lock beside DB path |
| Secrets | `SIGNALPILOT_*` env, optional OS keyring; never in YAML commits |

## Runtime modes (`Mode` enum)

- **paper** (default): `PaperBroker` only — no private exchange order APIs.
- **testnet**: live adapter against venue sandbox **only** when `capabilities.sandbox_supported` and CCXT test URLs differ from production.
- **live**: requires CLI flag `--i-understand-the-risks` (`test_live_gate.py`).

There is **no** separate `BACKTEST`, `SHADOW`, or `SHADOW` execution mode in code today (master prompt targets these in later phases).

## High-level data flow

```mermaid
flowchart LR
  MTB[MyTraderBot API / Webhook] --> Poll[Poller / Webhook]
  Poll --> Norm[normalize_signal]
  Norm --> Filter[signals/filters]
  Filter --> Exec[ExecutionManager]
  Exec --> Risk[RiskGuard + PositionSizer]
  Risk --> Adapter[Paper / CCXT / Bitunix]
  Adapter --> Ex[Exchange]
  Exec --> DB[(SQLite)]
  GUI[FastAPI GUI] --> Config[config + secrets]
  GUI --> Exec
```

## Module map

| Package | Responsibility |
|---------|----------------|
| `signalpilot/signals/` | MTB client (`/ext/*` v2), models, poller, webhook HMAC, filters |
| `signalpilot/execution/` | `ExecutionManager`, idempotent client order IDs, startup `reconcile_on_startup` |
| `signalpilot/risk/` | Kill switch, daily loss / drawdown, sizing (`Decimal` for step rounding) |
| `signalpilot/exchange/` | Protocol adapter, factory, capabilities table, CCXT wrapper, paper, Bitunix spot/futures |
| `signalpilot/storage/` | SQLite schema: `processed_signals`, `risk_state`, `orders`, `positions` |
| `signalpilot/notify/` | Telegram helpers |
| `signalpilot/gui/` | Setup, bot control, i18n, auth |
| `signalpilot/cli.py` | `run`, `signals`, `paper`, `gui` entrypoints |

## Exchange architecture

- **Factory** (`create_adapter`): paper → `PaperBroker`; native `bitunix` → spot or USDT-M futures adapters; all other supported venues → `CcxtExchangeAdapter`.
- **Capabilities** (`capabilities.py`): conservative static flags per venue; runtime CCXT `has` may only narrow support.
- **Supported venues (12):** binance, bybit, okx, bitget, **kucoin**, gate, lbank, toobit, bitunix, mexc, xt, weex.

KuCoin is implemented **via CCXT**, not a dedicated native KuCoin module (Phase 1+ target per master prompt).

## MyTraderBot contract

- Subscriber REST: `MtbClient` → `https://mytraderbot.online/api/v1` with `/ext/signals`, cursor pagination, rate limit ≤60/min.
- Normalization: tolerant mapper in `signals/models.py` (v2 + legacy); distinct `account_risk_pct` vs stop-distance `risk_pct`.
- Webhook: `X-MTB-Signature` HMAC-SHA256, ±300s skew (`signals/webhook.py`).

## Persistence model

SQLite is the **intent and deduplication** store (not the exchange truth). Order rows use string statuses including `unknown` after reconcile. Financial columns use `REAL` (float), not `NUMERIC`/`Decimal` at DB layer — sizing uses `Decimal` where step logic matters.

## Process safety

- **InstanceLock**: one writer per DB path.
- **ProcessState**: stopped / running / paused / killed on `ExecutionManager`.
- **Live gate**: explicit CLI acknowledgement for `Mode.live`.

## Single points of failure / gaps (see AUDIT_REPORT.md)

- Single-process design (no leader election).
- No durable signal queue / outbox / DLQ.
- No formal order/position state machine enum in DB.
- No emergency engine module.
- Reconcile on startup exists but does not block all new orders until complete (partial enforcement in CLI paths).

## Backups (operator)

Pre-audit bundles recorded in `RUNBOOK.md` under repo parent `SignalPilot-backups/`.