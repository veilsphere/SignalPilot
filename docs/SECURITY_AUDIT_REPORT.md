# SignalPilot Atlas — Post-Merge Security Audit Report

Re-verified on rc/atlas-v1 after merging MyTraderBot live execution-events delivery (63ffbaf) with Atlas UI & A01-A14 remediations (a37324c).

| Control Area | Status | Evidence |
|---|---|---|
| A01 Action Target Integrity | PASS | Hidden signal_id/csrf_token never cached across swaps (app.js, Playwright). |
| A02/A03/A08 Fail-Closed Status | PASS | Unknown/stale telemetry never green; orders_allowed fail-closed. |
| A04/A05 Account & Paper/Live Isolation | PASS | Risk & PnL scoped to exchange:mode:account_scope; no unscoped sessionStorage PnL. |
| A06 Language & Open Redirect | PASS | GET /lang/{code} sets cookie + same-host relative redirect only; POST requires auth + CSRF. |
| A07 Strict CSP & Zero Inline JS | PASS | script-src self; object-src none; 0 CSP errors across 39 Chromium visits. |
| Auth, CSRF & Session Cookies | PASS | LoginGuardMiddleware, SecureSessionCookieMiddleware (HttpOnly, SameSite=Lax), CSRF on all POSTs. |
| Rate Limiting | PASS | Login brute-force guard + /api/troubleshooting 30 req/min (429 + Retry-After). |
| SQLi & Secret Redaction | PASS | Parameterized SQLite queries; Troubleshooting redacts api_key/secret/token/passphrase. |
| Minimum API Permissions | PASS | Read + Trade only; Withdrawal permission never required. |
| Secret Scan (Tracked Files) | PASS | git grep pattern scan returned 0 matches (SECRET_SCAN_CLEAN=1). |
| Dependency Pinning & CVE Audit | PARTIAL | 74 packages pinned in constraints.txt. Honest note: pip-audit is not installed on host; run pip-audit -r constraints.txt in CI before public release. |
