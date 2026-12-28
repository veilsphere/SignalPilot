# SignalPilot Atlas Remediation State

- **Branch**: `feat/atlas-upgrade`
- **Worktree**: `/home/admin/Documents/SignalPilot-atlas`
- **Baseline**: `6c7940df6c716cbfadbcb268bf6625676c919e40` (`upgrade/mtb-execution-engine`, v0.3.4)

| ID | Priority | Status | Verification / Notes |
|---|---|---|---|
| Stage 0 | — | DONE | Clean worktree created; Atlas Frontend overlay applied cleanly over exact baseline `6c7940d`; main repo untouched. |
| A01 | P0 | DONE | Multi-form action target integrity verified in `app.js` + headless Chromium Playwright regression (`A01_OK: true`). |
| A02 | P1 | DONE | Explicit healthy/degraded/stale/unknown states in `header_indicators`; never green on timeout/unknown (`tests/test_atlas_safety_risk_pnl.py`). |
| A03 | P1 | DONE | Authenticated read-only `GET /partials/operator-safety` partial with `as_of` UTC timestamp, account+mode scope, visibility-aware polling (`tests/test_atlas_safety_risk_pnl.py`). |
| A04 | P1 | DONE | `risk_breakdown` & `risk_first_screen` scoped with traceable timestamp, staleness warning, explicit estimate labeling, `None` for unknown (never `0`), aligned with JSON export. |
| A05 | P1 | DONE | Removed unscoped `sessionStorage` `sp_pnl_samples` and hardcoded `Europe/Berlin`/`en-GB`; authoritative server-side scoped PnL view with browser-locale UTC rendering. |
| A06 | P1 | DONE | `GET /lang/{code}` sets cookie + safe same-host relative redirect only; persisting Telegram operator language requires authenticated `POST /lang/{code}` + valid CSRF (`tests/test_atlas_security_and_format.py`). |
| A07 | P1 | DONE | Migrated inline `<script>` (`setup.html`) and all inline `on*` handlers to `app.js`; hardened CSP to `script-src 'self'; object-src 'none'` (0 CSP errors in Playwright). |
| A08 | P1 | DONE | Separated `signal_feed_state`, `reconcile_state`, `entry_gate_state`, `engine_status`, and `mode`; fail-closed `orders_allowed`. |
| A09 | P1/P2 | DONE (Partial for long secondary copy) | 100% key parity (1209 keys) & 0 placeholder mismatches across all 12 locales; `fa` 98.5%; core operator/risk/nav/reason keys translated across all 10 non-EN/FA locales; documented in `docs/LOCALE_AUDIT_REPORT.md`. |
| A10 | P2 | DONE | `ui_format.fmt_num` / `fmt_signed` hardened with controlled Decimal context + scientific fallback (`1e100`, `1e-30`, `NaN`, `Infinity`, `None`); 0 exceptions (`tests/test_atlas_security_and_format.py`). |
| A11 | P2 | DONE | Reproducible dependency constraints pinned in `constraints.txt` (74 packages); verified in `tests/test_atlas_resilience.py`. |
| A12 | P2 | DONE (Partial E501 cosmetic remaining) | Ruff reduced from **343** baseline errors to **261** (106 semantic/import fixes applied safely without altering engine logic; remaining 242 are E501 line-length). |
| A13 | P2 | DONE | Added localized `reason_glossary.py` with safe unknown fallback and `<bdi dir="ltr">` wrapping for symbols/numbers/IDs. |
| A14 | P1 | DONE (Isolated Paper/Mock) | Added `tests/test_atlas_resilience.py` covering duplicate signal idempotency, partial fill protection, restart/reconcile survival, and fail-closed stopped/killed states (0 real orders). |

## Release Candidate (rc/atlas-v1) Final Status
- Branch: rc/atlas-v1 | Merge 63ffbaf: 906209e8
- 12/12 Locales: 100.0% effective coverage (1,280 keys, 0 placeholder mismatches)
- Troubleshooting Center: 15/15 diagnostics, auth + rate-limit verified
- Ruff: 0 errors | Pytest: 1,268 passed, 0 failed
- Chromium QA: 39 visits, 12 locales, 7 viewports (360-1920px), 17 screenshots, 0 errors (Firefox/WebKit untested)
- Paper Soak: 300.0s, 1,958 requests, 0 HTTP errors, 0 SQLite locks, mid-soak restart PASS, RSS 83.2 -> 81.19 MB
- No git push, no live deploy, no real trades executed.
