# Phase 0 Audit Report

**Date:** 2025-11-30  
**Scope:** Full repo read via graphify + targeted module review; **no** live/testnet API calls; **no** `.env` inspection.

## Executive summary

SignalPilot is a mature **alpha** execution follower with solid tests (227 passing), conservative venue capability gating, paper-default safety, MTB v2 client/webhook, basic risk limits, idempotent client order IDs, and startup reconciliation hooks. It is **not** yet the full multi-exchange professional engine described in `MASTER_DEVELOPMENT_PROMPT.md` (no native KuCoin adapter, no emergency engine, no formal state machines, limited Decimal usage in persistence, no SHADOW/BACKTEST modes).

**Critical Phase 0 quality gate:** existing pytest suite → **PASS** (227 passed, 0 failed, 0 skipped).

## Languages and dependencies

- Python 3.11+; strict mypy on `signalpilot` package.
- Runtime deps: pydantic, pyyaml, typer, httpx, filelock, fastapi stack.
- Optional: `ccxt`, `keyring`, dev tools (pytest, ruff, respx).

No new dependencies added in Phase 0.

## Security findings

| Area | Status | Notes |
|------|--------|-------|
| Secrets in config YAML | Good | `_SECRET_FIELD_HINTS` validator; examples only |
| Secret loading | Good | Env/keyring; `load_secrets` never reads committed files |
| Live mode | Gated | `--i-understand-the-risks` required |
| Webhook auth | Partial | HMAC + timestamp skew; no idempotency store for webhook delivery |
| Log redaction | Partial | CLI `_redact_me_summary`; tests for redaction patterns |
| API key encryption at rest | Gap | `.env` file permissions helper exists; no field-level DB encryption |
| Withdrawal permission | Partial | CCXT path has `confirm_no_withdrawal` flag; not universal audit |
| RBAC / dashboard auth | Basic | GUI password/session; not full RBAC per master prompt |

## Financial calculation

- **Sizing:** `risk/sizing.py` uses `Decimal` for step floor rounding; most prices/qty elsewhere are `float`.
- **DB:** `REAL` columns for money — reconciliation risk for very small steps.
- **Risk:** Daily loss %, max drawdown, concurrent positions, per-symbol caps, open-risk book (in-memory + partial DB).

## Race conditions and concurrency

- Token bucket + thread lock in MTB client.
- Webhook uses `ThreadingHTTPServer` — handler must not assume single-threaded exchange access.
- **Gap:** No per-account distributed lock; multi-worker not supported.
- **Gap:** Timeout-after-accept order path not fully modeled (UNKNOWN status exists in DB/reconcile but not full execution state machine).

## Single points of failure

- One SQLite file per instance.
- Single process lock — second instance fails fast (good) but no HA.
- Exchange polling on startup: failure degrades reconcile but does not uniformly hard-stop entries.
- No independent Emergency Engine process.

## MyTraderBot integration

- Implements documented subscriber API and webhook signature scheme.
- Does **not** implement master prompt’s extended signal schema (OPEN/UPDATE/CANCEL actions, revision tracking, regime payloads) as first-class API.

## Exchanges

All 12 venues retained. KuCoin: CCXT with passphrase; capabilities flag sandbox, leverage, positions — **no** KuCoin-specific rate pools, unified account, or native WS reconciliation.

Bitunix: native REST (spot + futures) with dedicated tests.

## Test baseline

```
227 passed, 1 warning (Starlette/httpx deprecation), ~3.3s
```

Test modules cover: config, MTB client/v2, normalize, filters, poller, webhook, paper execution, risk, kill switch, CCXT adapter mocks, per-venue signing/precision tests, GUI smoke, live gate, locking, envfile, no-strategy guardrail.

**Gap vs master prompt §19:** Many mandatory fault scenarios (duplicate contradictory signals, WS disconnect, DB failure mid-order, concurrent workers, etc.) are **not** yet dedicated tests.

## Recommended Phase 0 decision

Proceed to Phase 1 **only** after owner review of this audit and `FEATURE_MATRIX.md`. Current codebase is healthy; expand rather than rewrite.