# SignalPilot Atlas Integration & Audit Remediation Plan

- **Branch / Worktree**: `feat/atlas-upgrade` at `/home/admin/Documents/SignalPilot-atlas`
- **Baseline Commit**: `6c7940df6c716cbfadbcb268bf6625676c919e40` (`upgrade/mtb-execution-engine`, v0.3.4)
- **Safety Boundaries**: Isolated local Paper/temp-DB testing only. Zero VPS deployment, zero GitHub push, zero Live trading activation, zero secret/config modification.

## Work Units
1. **Stage 0 (Done)**: Clean worktree, Atlas Frontend overlay applied, baseline tests & Ruff count (343) recorded.
2. **Unit 1 — A10, A06, A07**:
   - A10: Safe `fmt_num` / `fmt_signed` with controlled Decimal context & scientific fallback (no `InvalidOperation`).
   - A06: Harden `/lang` — guest GET sets safe cookie + relative redirect only; persistent Telegram operator language requires authenticated POST + CSRF.
   - A07: Migrate inline `<script>` (`setup.html`) and inline `on*` handlers into `app.js`; tighten CSP (remove `unsafe-inline`/`unsafe-eval` from `script-src`, add `object-src 'none'`) and verify cookie/security headers.
3. **Unit 2 — A02, A03, A08**:
   - Separate `signal_feed_state`, `reconcile_state`, `entry_gate_state`, `worker_state`, `execution_mode` with real `as_of` UTC timestamp and account+mode scope; never show green on timeout/unknown; fail-closed backend enforcement.
   - Authenticated read-only `GET /partials/operator-safety` partial with visibility-aware HTMX polling, exponential backoff, manual refresh, and zero duplicate timers.
4. **Unit 3 — A04, A05**:
   - A04: Scope `risk_first_screen` & `risk_breakdown` to account/mode/exchange with traceable timestamp & staleness flag; label estimates explicitly, never show unknown risk as `0`; align UI and JSON export.
   - A05: Authoritative server-side PnL timeline scoped by account+mode+exchange+period with UTC timestamps rendered in user locale/timezone; remove unscoped `sessionStorage` `sp_pnl_samples` & hardcoded `Europe/Berlin`/`en-GB`; show unavailable when unsynced.
5. **Unit 4 — A01, A13, A14, A11, A12**:
   - A01: Multi-form action target integrity verification (unit + Playwright).
   - A13: `reason_code` glossary + localized labels + `bdi dir="ltr"` for symbols/numbers/IDs in RTL.
   - A14: Isolated Paper/mock resilience tests (partial fill, duplicate signal idempotency, restart/reconcile recovery, worker stopped).
   - A11: Reproducible dependency constraints lockfile (`constraints.txt`) + verification.
   - A12: Fix high-value semantic Ruff lint issues without altering engine logic; record baseline vs final count.
6. **Unit 5 — A09 (12-Locale Audit & Translation)**:
   - Complete 100% key parity across 12 locales, translate genuine untranslated UI strings in 10 non-EN/FA locales, preserve placeholders & confirmation phrases, generate automated locale coverage report with technical allowlist.
7. **Unit 6 — Full QA, Headless Browser Matrix, Docs & Local Commit**:
   - Full `pytest -q`, `compileall`, `node --check`, `git diff --check`, `ruff check`.
   - Headless Chromium Playwright QA across routes, Simple/Pro, light/dark, 390/1440, LTR & RTL locales + A01 browser check + screenshots.
   - Update `CHANGELOG.md`, `STATE.md`, and commit cleanly on `feat/atlas-upgrade`.
