# Implementation Plan (Phases 1–6)

**Prerequisite:** Phase 0 docs committed; baseline tests green (227/227).

**Rules:** Default PAPER; no live keys in tests; Decimal for new money paths; KuCoin primary; keep all venues; stop on failed critical gate.

## Phase 1 — Signal Gateway, DB integrity, Risk, KuCoin

1. Extend signal ingestion: durable queue table, idempotency keys, DLQ for poison messages; webhook replay protection store.
2. Document and optionally implement MTB API vNext alongside v2 (backward compatible).
3. Risk engine: weekly loss cap, explicit portfolio risk %, config versioning stub + audit table.
4. Migrate critical sizing/persistence paths toward `Decimal`; migration plan for SQLite (new columns or shadow tables).
5. **KuCoin:** native adapter module (UTA/classic, futures, ClientOid, reconcile) with respx/contract tests — CCXT remains fallback behind feature flag.
6. Tests: duplicate signal, invalid signature, expired signal, risk cap rejection.

**Gate:** pytest green; KuCoin adapter tests do not hit network; no LIVE without flag.

## Phase 2 — Execution engine & position lifecycle

1. Formal order/position/signal state enums + transition log table.
2. Intent-before-submit transaction pattern; UNKNOWN blocks duplicate client IDs.
3. Per-account asyncio/thread lock for adapter calls.
4. Position guardian: partial TP fills, SL integrity checks, UNPROTECTED handling.
5. Reconcile: forbid new entries until startup reconcile completes (configurable strict mode).

**Gate:** scenarios 6–9, 15–16, 31–32 from master prompt at least stubbed as integration tests.

## Phase 3 — Emergency, regime, multi-exchange risk, recovery

1. `EmergencyEngine` module (L1–L3) independent of execution loop.
2. Market regime consumer (NORMAL…CRISIS) with expiry validation.
3. Multi-venue risk aggregation (read-only positions from configured adapters).
4. WS reconnect + REST fallback patterns for KuCoin private stream.

**Gate:** regime CRISIS test stops entries; emergency does not cancel protective orders (scenario 31).

## Phase 4 — BACKTEST, SHADOW, fault injection

1. `Mode.backtest` and `Mode.shadow` technically unable to call `create_order` on live adapters.
2. Historical signal replay harness.
3. Expand fault injection suite toward master prompt §19 list.

**Gate:** shadow places zero orders in integration test; backtest no look-ahead test.

## Phase 5 — Dashboard, Telegram, analytics feedback

1. GUI pages: Emergency, Regime, Audit, Health.
2. Telegram allowlist + sensitive command tokens.
3. Secure feedback API to MTB (event types listed in master prompt).

## Phase 6 — AI analytics & production readiness audit

1. Read-only AI suggestions with evidence schema; no order placement.
2. Production acceptance checklist from master prompt §22.
3. Final security review, dependency audit, RUNBOOK hardening.

## Out of scope (unchanged product boundary)

- Strategy generation, indicator engine, optimizer, historical **strategy** backtester (`docs/PROMPTS.md`).