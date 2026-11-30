# L3 emergency reduction policy (2026-11-30)

## What L3 does in code

When `EmergencyLevel.level_3` is active, `emergency.actions.execute_authorized_reduction` issues **market reduce/close** orders per open sqlite position row, using `reduce_pct` from `emergency.l3_reduce_pct` (default 100%).

L2 cancels **pending entry** orders only (`leg=entry`); protective `sl`/`tp*` legs are never cancelled by L2.

## Auth gap (not invented here)

Master prompt requires **pre-authorized** L3 with admin confirmation. This repo implements:

- Persisted emergency level + idempotent `emergency_triggers` keys
- CLI/GUI kill switch and risk stops
- Telegram `/emergency` → one-time `/confirm <token>` before sensitive actions

It does **not** implement a separate owner-signed L3 authorization token or multi-user RBAC. Operators must treat L3 enablement (`emergency.auto_apply_l3`) as **off by default** until policy is defined off-repo.

## Recommended operator policy

1. Keep `emergency.auto_apply_l3: false` in YAML.
2. Enable L3 only after written runbook approval and testnet/shadow validation.
3. Use `emergency.l3_reduce_pct` below 100 for staged de-risking when appropriate.