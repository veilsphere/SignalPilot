# Production Readiness Checklist (Phase 6)

**Status as of 2026-11-30:** NOT ready for live production review.

| Criterion (master prompt §22) | Status |
|------------------------------|--------|
| Duplicate signal → duplicate order prevented | Partial (queue + clientOrderId) |
| UNKNOWN order → no duplicate without reconcile | Partial |
| Trades outside risk policy blocked | Partial (portfolio/daily/weekly) |
| Every fill has protection status tracked | Partial (guardian audit) |
| Restart preserves position management | Partial (reconcile + strict gate) |
| Site outage does not drop protection | Partial |
| Size matches exchange rules | Partial (Decimal steps + adapter precision) |
| No withdrawal access | Operator + config flag |
| Emergency engine independent & tested | Partial (L2/L3 actions wired; L3 needs policy) |
| UNKNOWN blocks reconcile | Partial (global block + transition audit) |
| Secrets protected | Partial (env/keyring; no DB encryption) |
| Paper/shadow evaluated | Partial |
| LIVE requires explicit confirmation | Yes (CLI flag) |

Run `.venv/bin/pytest -q` before any production discussion.