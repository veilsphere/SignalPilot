## [Atlas RC1 (rc/atlas-v1)] — 2026-12-28
- Merged MyTraderBot live execution-events delivery (63ffbaf, merge 906209e8) with zero conflicts.
- Added Troubleshooting Center (/system/troubleshooting & rate-limited GET /api/troubleshooting) covering all 15 diagnostics.
- Completed 100% 12-locale localization (1,280 keys each, 0 missing/extra/placeholder/untranslated errors).
- Added 14-scenario MyTraderBot reliability suite (tests/test_mtb_reliability.py) and reusable 24h Paper soak harness (scripts/paper_soak_test.py).
- Upgraded app.js polling to pause when document.hidden is true and resume on visibilitychange with disconnect tracking.
- Resolved all Ruff lint/format errors (0 errors) and verified 1,268/1,268 pytest tests.
## [Unreleased — feat/atlas-upgrade] - 2026-12-28

### Added
- Integrated SignalPilot Atlas GUI/UX overlay (`console.css`, Inter & Vazirmatn fonts, light/dark themes, responsive RTL/LTR layout).
- Authenticated read-only `GET /partials/operator-safety` partial with `as_of` UTC timestamp and account+mode scope (A02/A03/A08).
- Localized machine reason-code glossary (`signalpilot/gui/reason_glossary.py`) with safe unknown fallback and RTL `<bdi dir="ltr">` isolation (A13).
- Reproducible dependency constraints lockfile `constraints.txt` (A11).
- 12-locale audit report (`docs/LOCALE_AUDIT_REPORT.md`) and automated regression suites (`test_atlas_security_and_format.py`, `test_atlas_safety_risk_pnl.py`, `test_atlas_resilience.py`, `test_atlas_i18n_audit.py`).
- Headless Chromium Playwright QA report & 13 desktop/mobile screenshots under `docs/qa-screenshots/`.

### Security & Fixes
- **A01 (P0)**: Preserved multi-form action target integrity (`signal_id`, CSRF, URL, method) across HTMX refreshes and UI state restores.
- **A04 (P1)**: Scoped `risk_breakdown` and `risk_first_screen` with traceable timestamps, staleness warnings, explicit estimate labels, and `None` (never `0`) for unknown risk; aligned JSON export and UI.
- **A05 (P1)**: Removed unscoped `sessionStorage` `sp_pnl_samples` and hardcoded `Europe/Berlin`/`en-GB`; scoped PnL view to account+mode+exchange with browser-locale UTC timestamps.
- **A06 (P1)**: Hardened `/lang/{code}` so guest `GET` sets cookie + safe same-host relative redirect only, while persisting Telegram operator language requires authenticated `POST /lang/{code}` + valid CSRF.
- **A07 (P1)**: Removed inline `<script>` (`setup.html`) and all inline `on*` event handlers; tightened CSP to `script-src 'self'; object-src 'none'`.
- **A09 (P1/P2)**: Achieved 100% key parity (1209 keys) and 0 placeholder mismatches across all 12 locales; translated core operator/risk/nav/reason strings across all 10 non-EN/FA locales.
- **A10 (P2)**: Fixed `ui_format.fmt_num` / `fmt_signed` for extreme exponents (`1e100`, `1e-30`), `NaN`, `Infinity`, and `None` with controlled Decimal context and scientific fallback.
- **A12 (P2)**: Reduced Ruff lint count from 343 to 261 (106 semantic/import fixes without touching execution engine logic).
## 0.3.3

- Apply API `suggested_leverage` before liquidation / margin checks (was YAML leverage).
- Honor API `min_liq_distance_pct` under `follow_api` on USDT-M entries.
- Reconciler open-signal walk also filters by `exchange.market_type`.
- Restart note: trader unit must be restarted to load adaptive poll `market_type`.

## 0.3.2 — API adaptive futures leverage listen (2026-12-08)

- Parse `leverage_mode`, `adaptive_sizing`, `suggested_leverage`, `min_liq_distance_pct`, `futures_sizing` from MyTraderBot `/ext/signals`.
- With `signals.follow_api`, execution leverage prefers API suggested/adaptive leverage (fallback to local YAML).
- Poller requests `market_type` matching `exchange.market_type`; refuse spot/futures mismatches.
- Tests: `tests/test_api_adaptive_leverage.py`.

# Changelog

## v0.3.1 — 2026-12-05 — Safe defaults on every git pull

Fail-closed factory risk caps apply with **zero manual config** after `git pull` + install.
- Missing YAML keys filled; values looser than safe caps clamped on startup (backup written).
- `risk.allow_unsafe_override: true` required to loosen past caps (WARNING every start).
- `follow_api` cannot bypass strategy deny/allow or portfolio guards.
- Startup / GUI “Risk guards ACTIVE” banner with effective values.
- `scripts/update.sh` + `scripts/update.ps1` (never touch `.env`, never close positions).
- Shipped `configs/`, presets, `.env.example`, README Update/Install section.

## v0.3.0 — 2026-12-05 — Portfolio risk guards

Added fail-closed portfolio risk guards after the Dec 4 #154 stop-loss cluster.
- Strategy allowlist/denylist (`strategy_deny`); #154 denied by default.
- Risk-based sizing (1% of balance per trade by default); signals with SL distance > 6% are rejected.
- Caps: max 5 open positions, 2 per strategy, 2 new entries per hour, 2 correlated alts per cluster.
- Daily loss stop at -3% (new entries blocked until the next UTC day).
- Max drawdown kill switch at -10% from peak (manual reset).
- Losing-streak brake: 3 consecutive SLs pause entries for 12h.
- Dec 4 replay test: #154 gets no entries; daily loss stays <= 3%.
- Deploy notes: docs/RISK_GUARD_20261205.md (server config keys must be set).

## [Unreleased]

### Deep bug hunt after futures / capital / pagination (2026-12-02)

- Startup and sizing logs now print the binding total-open cap (YAML `max_portfolio_risk_pct` when tighter), not only the env default 6%.
- Overview open-order counts ignore leftover local SL/TP; unfilled entries without a position stay working. Startup reconcile marks flat protective rows cancelled from the combined open+stop list without per-order GET bursts.
- KuCoin futures untriggered stops cancel via `DELETE /api/v1/stopOrders/{id}`; 100004 / already-gone is treated as success for local state; `fetch_open_orders` merges `GET /api/v1/stopOrders`. Contracts missing a multiplier are skipped.
- 1-lot even TP splits place a single remaining TP instead of failing every leg. Protective stop/TP ticks snap by position side, not close-order side. Flex-transfer amount is a quantized decimal string.
- MTB `ReadTimeout` is a retried client error in the poll loop (no systemd crash). `/control/kill` flashes `kill_stop_failed` if the worker is still running after the kill switch is set.
- Signal-outcome chip SQL and card queries share a deterministic order tie-break and deprioritize leftover protective rows when the position is closed.
- Tests: `tests/test_bugfix_mtb_execution.py` plus updates in kucoin/risk/orders tests.

### Futures risk & capital settings panel (Pro `/risk`)

- Expanded the existing Risk page into a mobile-friendly futures capital panel: per-trade risk %, leverage, margin mode, position caps, daily/weekly/drawdown limits, kill flatten, and daily-limit behavior.
- Server-side “risky change” confirmation (higher leverage, cross margin, looser caps) with CSRF unchanged; invalid values redirect with friendly errors instead of HTTP 500.
- Saving writes `configs/local.yaml`, preserves unrelated fields, and stop-then-starts a running local worker so YAML reloads without disarming live start.
- Locales: new/edited copy in all 12 languages; approximate isolated liquidation hint in the UI (not a guarantee).
- Tests: `tests/test_gui_risk.py`.

### Execution intelligence (liquidation guard, margin fit, protective plan) (2026-12-02)

- Isolated USDT-M liquidation-aware entry guard (`signalpilot/risk/liquidation.py`): conservative
  mark-style estimate, skip reason `stop_beyond_liquidation` (permanent).
- Margin-fit clamp when free USDT is below planned margin (`signalpilot/risk/margin_fit.py`);
  definite venue rejects use stable `definite_venue_reject` and are no longer sticky-transient.
- Local leftover SL/TP hygiene (`signalpilot/execution/leftover_hygiene.py`) after site close and
  startup reconcile; protective placement uses `protective_plan.py` (fail-closed snap, 1-lot TP).
- Operator bar: positions vs cap, configured risk labels, approximate isolated liquidation distance
  at configured leverage (read-only).
- Tests: `test_liquidation_guard`, `test_margin_fit`, `test_leftover_hygiene`,
  `test_protective_plan`, `test_entry_reasons`; locale keys in all 12 catalogs.

### Order audit logs + lighter KuCoin private API usage (2026-12-02)

- New `exchange_order_events` table and `signalpilot/execution/order_audit.py`: durable
  place/cancel/close/reject/skip events mirrored to operator audit (`order_place`,
  `order_place_failed`, `exchange_error`, …) with redacted KuCoin code, message, and
  request id when present.
- `signalpilot/exchange/venue_error.py` parses KuCoin HTTP/API errors; adapter hooks
  persist failures without logging secrets; HTTP 429 honors `Retry-After` (capped) with
  limited retries and a fresh signature on each attempt.
- Execution manager skips post-create `fetch_order` reconcile on definite venue rejects;
  reuses a single equity fetch per entry; KuCoin coalesces account-overview calls (~3s);
  existing per-symbol leverage/margin cache is kept; order GET retries relaxed to two
  steps `(0.0, 0.5s)`. Rate limiter stays 10/s spot and 5/s futures, with a 0.1s private
  min interval and a 429 pause.
- Orders dashboard explanations prefer stored KuCoin codes (`order_explain_kucoin_code`).

### Dashboard list pagination (signals, orders, transitions)

- `/system/signals`, `/system/orders`, and `/system/transitions` use SQL `LIMIT`/`OFFSET` with
  full-set summary counts; shared pager partial and locales; nav badge uses real processed-signal
  total instead of loading the full table on every page.
- Tests: `tests/test_gui_pagination.py` plus existing GUI tests; pytest **695** passed.

### MyTraderBot Subscriber API v2.2.0 capital fields (2026-12-02)

- Parse and persist `account_risk_frac`, `position_notional_pct`, `initial_margin_pct`,
  `rank`, `planned_rr`, and `risk_level` on `NormalizedSignal` (fail-closed on inconsistent
  frac/pct; `rank` never derived from `score`).
- follow_api sizing: per-trade risk clamped to `min(API, max_risk_pct, sizing.risk_pct)`;
  optional `position_notional_pct` notional cap; documented five-step clamp order.
- Poll/webhook batches: closes/cancels/expired first, then opens by `rank` desc (null last);
  queue priority uses `rank` when present.
- Signals dashboard list shows rank and API sizing fields when present (all locales).
- Tests extended in `test_mtb_api_v2`, `test_risk_sizing`, `test_follow_api`.

### KuCoin USDT-M futures guards (code + tests) (2026-12-01)

- Native `KuCoinAdapter` USDT-M: contract sizing in **base coins** with `lotSize × multiplier` increments; API `size` sent in lots; fills/positions normalized back to base and fail closed if the multiplier is missing.
- `connect()` for `usdt_swap` requires verified **one-way** position mode (`GET /api/v2/position/getPositionMode`) and static `reduce_only`; hedge mode fails closed. Official `switchPositionMode` body fixed (no auto-switch in the trading loop).
- Futures orders default `marginMode=ISOLATED`, `leverage=1`, `positionSide=BOTH`; exits/SL/TP require `reduceOnly=true`; protective calls with `reduce_only=False` are refused.
- Futures **equity** uses `account-overview` `accountEquity` (so isolated margin lock is not a false drawdown). Isolated/transferable funds are `availableBalance` via `fetch_available_quote`. Optional spot-host Flex Transfer helper `flex_transfer_trade_to_contract` (not invoked by the loop).
- `VenueCapabilities` for `kucoin`: `reduce_only=True`. GUI tip `tip_kucoin_swap` mentions classic futures wallet USDT.
- Tests: extended `tests/test_kucoin_orders.py`; pytest **660** passed.

## [0.2.0] — 2026-12-01

### Bug hunt (dashboard stop honesty, follow-API too_old, start --once) (2026-12-01)

- Dashboard Stop no longer flashes "stopped" without checking the trader unit. `BotController.stop` waits out `deactivating` and returns the real unit status; a unit that stays up redirects with `error=stop_failed` (all 12 locales). Telegram stop already re-checked status and now inherits the same wait.
- Follow-API now re-evaluates sticky local-filter skips (`too_old`, score, strategy/side allowlists, missing SL/TP, …) so a live-channel row skipped as too old before the option was turned on can still be entered. Operator symbol denylist, paper-channel, and inactive labels stay sticky.
- `signalpilot start --once` no longer starts Telegram getUpdates, uses a shorter MTB HTTP timeout, and exits with an error if the one-shot poll exceeds 60s — so an MTB key in env/keyring cannot hang a paper smoke run.
- Public dashboard HTTP without TLS is still documented only (no TLS setup invented). Packaged default mode remains paper; `follow_api` packaged default remains off.
- Tests: `tests/test_botctl_systemd.py`, `tests/test_gui.py`, `tests/test_follow_api.py`, `tests/test_live_gate.py`; pytest **626** passed.

### Installer and operator docs for a fresh server install (2026-12-01)

- Packaged GUI and Telegram units omit `NoNewPrivileges` and set `SIGNALPILOT_TRADER_UNIT=signalpilot-trader.service`; status uses unprivileged `systemctl is-active`. The trader unit keeps `NoNewPrivileges=true`.
- `install_server.sh` does not stop a running trader (`disable` without `--now`, plus a warning if the unit is active). RUNBOOK and README now document that. Ordinary Stop still keeps `data/live_start_armed`. Packaged `follow_api` stays off; `symbol_deny` stays empty. The project default remains paper.

### Operator symbol denylist in the dashboard (2026-12-01)

- The dashboard can add or remove one or more banned symbols (Filters page, and the simple account home after setup). The worker skips new entry signals for those symbols with skip reason `symbol_denied`. Matching is venue-safe: `BTC/USDT`, `btcusdt`, and `BTC/USDT:USDT` are the same symbol.
- This operator block still applies when follow-API mode is on. Already-open positions on a newly banned symbol are not closed automatically.
- The list is stored in gitignored `configs/local.yaml` (`signals.symbol_deny`); the packaged default is an empty list. Add/remove is login+CSRF protected and written to the operator audit log.
- Tests: `tests/test_symbol_denylist.py`, `tests/test_gui_symbol_deny.py`.


### Follow-the-API execution mode and manual close (2026-12-01)

- New opt-in `signals.follow_api` (default **off** in packaged configs). When on, the MyTraderBot API is the source of truth for active/live signals: local extra entry filters are bypassed (regime, reconcile hold, portfolio/symbol caps, signal age, automatic entry pauses). Paper or inactive API labels are still respected. Operator kill and operator-initiated emergency still apply. PAPER, SHADOW, and BACKTEST still cannot place real live orders.
- If the API reports a signal closed, cancelled, or manually closed, the matching exchange position is flattened and outstanding entry/SL/TP/reduce orders are cancelled on the existing poll and HMAC webhook paths.
- Operators can close an open position from the dashboard (confirm + CSRF) and from the Telegram allowlist (`/close` or a Close button on `/positions`, 30-second confirm). Failures are reported honestly; no fills or PnL are invented. Actions are written to the operator audit log.
- Tests: `tests/test_follow_api.py`, `tests/test_operator_manual_close.py`.


### Web GUI mobile drawer open + static cache bust (2026-12-01)

- Cache-busted `/static/` URLs (`?v=` content hash) on dashboard and login pages so phones do not keep stale `app.js` after deploy. Mobile drawer uses logical `inset-inline-start` (RTL-safe), drops `overflow-x: clip` on `.shell`, and opens on every hamburger tap even when `matchMedia` disagrees; init runs when the document is already interactive.

### Web GUI mobile header and navigation drawer (2026-12-01)

- Operator dashboard at phone widths (~390px) gets a hamburger that opens an off-canvas sidebar drawer (RTL-safe), backdrop dismiss, and a compact header row so tickers scroll inside the bar instead of widening the page. Language, theme, and logout stay in the header.
- Locale keys `nav_open_menu` / `nav_close_menu` in all 12 languages. Tests: `tests/test_gui_mobile_header.py`.

### Telegram worker status and start/stop of the trader unit (2026-12-01)

- `/start` and `/status` could show the worker as off (and close the entry gate) while `signalpilot-trader.service` was running, because `signalpilot-telegram.service` did not set `SIGNALPILOT_TRADER_UNIT`. The telegram unit now sets that env var so status uses unprivileged `systemctl is-active`, same as the dashboard.
- `NoNewPrivileges` is dropped on the telegram unit (kept on the trader unit) so `sudo -n signalpilot-trader-ctl` can start/stop the trader. The telegram worker also defaults `SIGNALPILOT_TRADER_UNIT` if the unit env is missing. LIVE start is still refused when `data/live_start_armed` is absent; if the arm file already exists, Start may start the unit. Failed start/stop report an error plus the real snapshot — never a false "started".
- Tests: `tests/test_telegram_gui_control.py`; pytest **584** passed.

### Telegram icons and mobile header (2026-12-01)

- Operator Telegram messages use consistent Unicode icons (brand, mode, worker on/off, entry gate, positions, emergency, regime, kill switch, reports, section labels, and panel buttons). Confirm/Cancel stay clearly labeled (✅ / ❌).
- `/start` and `/status` share a compact one-fact-per-line header for phone-width chats: no duplicate brand, no wide monospaced walls, no long Europe/Berlin suffix (time stays Europe/Berlin with a short CET/CEST label). Welcome no longer repeats mode/worker on a wrapping mid-dot line.
- Still honest: no balance, session PnL, or invented "connected" state; LIVE start from Telegram is refused immediately. Tests: `tests/test_telegram_ux.py`; pytest **576** passed.

### Dashboard Start could not see or start the trader unit (2026-12-01)

- The operator "New entries" card stayed "worker off" after Start because the GUI service had `NoNewPrivileges=true`, so `sudo -n signalpilot-trader-ctl` failed. Status now uses unprivileged `systemctl is-active`. The GUI unit no longer sets `NoNewPrivileges`. Failed starts redirect with `error=start_failed` instead of a false "started" flash.
- Tests: `tests/test_botctl_systemd.py`.


### Telegram operator UX (HTML reports, confirms, panel copy) (2026-12-01)

- Telegram messages use HTML parse mode: labeled status/report/digest layouts, Europe/Berlin timestamps, entry-gate honesty (no balance or session PnL), skip summaries by reason (not identical row spam), and localized Confirm/Cancel buttons.
- `/start` welcome, `/help`, `/status`, `/health`, and `/positions` read as a compact control panel; confirm prompts explain what will happen. LIVE worker start stays refused from Telegram without a pending confirm.
- Locale keys added/updated across all 12 languages; Persian copy refreshed for reports and confirms. Tests: `tests/test_telegram_ux.py` and updates to operator/UI pass tests; pytest **573** passed.

### Dashboard Start could not see or start the trader unit (2026-12-01)

- The operator "New entries" card stayed "worker off" after Start because the GUI service had `NoNewPrivileges=true`, so `sudo -n signalpilot-trader-ctl` failed. Status now uses unprivileged `systemctl is-active`. The GUI unit no longer sets `NoNewPrivileges`. Failed starts redirect with `error=start_failed` instead of a false "started" flash.
- Tests: `tests/test_botctl_systemd.py`.


### Operator audit log and honest entry gate (2026-12-01)

- `/system/audit` is a readable operator log (Europe/Berlin times, filters, pagination): setting changes, logins and failed logins (no passwords), worker start/stop, emergency L1 pause/resume, entry-gate flips with reason, Telegram commands (no tokens), entered/skipped signals, HTTP 4xx/5xx and application errors, dashboard start, and regime changes only when the state actually changes.
- The "New entries" card states the real reason (worker stopped, emergency, kill switch, regime) instead of a generic disabled label when live mode is armed. A dashboard Resume control clears L1 (L2/L3 stay). When the gate is open but MyTraderBot rows are paper or inactive, the bar and overview say so.
- Skip reasons distinguish `site_paper` and `signal_inactive`. `BotController.status` still sees a live child pid if the detached trader unit is not running. Startup reconcile is written to the audit log. Identical CAUTION regime ticks no longer flood `state_transitions`.
- Tests: `tests/test_operator_audit.py` (and updated filter tests); pytest **564** passed.

### Telegram admin panel, workers, and reports (2026-12-01)

- `/start` `/menu` `/home` open a welcome admin panel (not start-worker); worker start is `/worker_start` with confirm; LIVE refuses immediately from Telegram.
- `/confirm` without a token shows usage text; panel callbacks (`sp:panel:*`, `sp:lang:*`); regime/emergency report lines collapse consecutive duplicates.
- Dedicated `signalpilot telegram-worker` + `signalpilot-telegram.service` (poll owner); `signalpilot-trader.service` installed disabled with live arm file gate via `trader-service`.
- Tests extended (`test_telegram_operator`, regime collapse, poll owner, botctl systemd); pytest **552** passed.
- Logging redacts Telegram bot tokens in `api.telegram.org/bot…` URLs (httpx getUpdates lines) and `SIGNALPILOT_TELEGRAM_BOT_TOKEN` values.

## [0.1.0] — 2026-12-01

### Bug hunt (2026-12-01)

- Transient entry failures (`process_*`, `awaiting_reconcile`, emergency/regime blocks, `create_order:` / `leverage:` errors) no longer become sticky skips or rejected queue rows, so a later poll can retry and keep the real reason instead of looking like `too_old`. Permanent rejects such as `max_portfolio_risk_pct` stay sticky. A successful retry clears the transient skip. A second `handle_signal_opened` for a trade already in the book is idempotent success (`already_open`), not a false skip.
- `/system/telegram/save` validates digest hour (0–23) and poll interval (0.5–60s) and redirects with a localized error instead of HTTP 500 from pydantic.
- Shadow mode no longer forwards `set_leverage_and_margin` (or withdraw/transfer/close_position) to a live or testnet inner adapter.
- Stale Telegram unit tests updated for the confirm + allowlist command API.
- `tests/test_bug_hunt_t114u.py`; pytest **545** passed (independent re-run).

### Telegram reporting and operator page (2026-12-01)

- `/system/telegram` dashboard: masked token, admin chat id, digest settings, getMe probe; GUI-owned single `getUpdates` poller and daily digest.
- Strict allowlist (empty list denies all); confirmed pause/resume/start/stop/emergency; `/report` `/digest` from sqlite; callback keyboards; 12-locale bot strings.
- `tests/test_telegram_operator.py`, `tests/test_gui_telegram.py`.
- Follow-up: CSRF field on the Telegram forms uses the session token; save/test flash and error messages are wired; reports/digests use the operator language (Persian included); probe errors never include the bot token.

### Performance page UX (2026-12-01)

- Redesign `/system/performance` with a session hero, activity counts, and plain-language explanations. Missing fields stay omitted; no invented balances, PnL, or win rates.
- Fix the session PnL chart (performance, Pro overview, and simple dashboard): draw stored points with a readable height, show a designed empty state when there is no history, and refresh every 60 seconds via `/partials/session-pnl`.
- `tests/test_gui_performance.py`; pytest **517** passed.

### ChatGPT visual pass (2026-12-01)

- Sidebar shell layout, operator pill strip, mockup tokens/cards/tables/alerts; fa uses local Vazirmatn only. No LIVE CTA. pytest **371**.

### Amateur dashboard UX (2026-12-01)

- Fix `/system/positions` 500 (duplicate template kwarg); overview balance/connections/results; KuCoin setup tips; page intros (en/fa); logs layout.
- pytest **371** passed.

### Dashboard + Telegram UX (2026-12-01)

- Ops-console visual system (light default), sticky operator bar, reorganized nav, wired `/system/*` templates.
- Emergency page with spelled-out L1/L2/L3 + typed confirmation; Telegram restricted command set and 30s L2 confirm.
- `tests/test_gui_ui_pass.py`; pytest **367** passed. Production still **NOT** ready.

### Capital hardening (2026-12-01)

- Optional Fernet encryption for secret keys in `.env` (`SIGNALPILOT_SECRETS_KEY`, `cryptography`).
- Instance lock stale-PID break; shadow mode uses paper inner when venue has no sandbox (e.g. Bitunix).
- L3 emergency reduction qty via `Decimal`; tests `test_capital_hardening.py`; pytest **356** passed.

### Phase A + B complete (2026-12-01)

- GUI `/system/unknown`, `/system/transitions`; analytics `/api/analytics/portfolio`.
- KuCoin WS order event normalize; portfolio `refresh_labels`; 12-venue paper factory tests.
- **Bug:** L3 reduction gated on `auto_apply_l3`; shadow ccxt mutation guard; position `closed`→illegal transition audited.
- `tests/test_phase_ab_complete.py`; pytest **327** passed.

### Bug hunt after 4e93fed (2026-11-30)

- Fix UNKNOWN reconcile terminal status mapping (canceled ≠ filled).
- Fix crash-recovery clientOrderId leg parsing; thread-safe Telegram DB reads in `start`.
- Telegram `/resume` respects kill switch; poll loop survives command exceptions.
- Regression: `tests/test_bug_hunt_4e93fed.py`; pytest **308** passed.

### Continue after dda8243 (2026-11-30)

- Telegram `TelegramPollService` optional in `start` when `notifications.telegram` + env token.
- MTB regime `GET /ext/market-regime` in poller; `backtest.replay` paper harness.
- Webhook CLI replay store with `--config`; GUI `/system/queue`; signal transition validation.
- UNKNOWN reconcile `unknown_cleared` audit; portfolio Decimal notional + registry cap; KuCoin WS dedupe reset.
- pytest **304** passed.

### Guardian + reconcile deepening (2026-11-30)

- `detect_manual_sl_removal`, `recover_crash_before_persist`, fill-during-cancel in `cancel_order` / `_cancel_signal_orders`.
- Telegram `execution_control` (pause/resume/L2); GUI `/system/guardian`.
- §19 tests **10, 14, 15 E2E, 27, 34**; pytest **296** passed.

### Fault matrix + WS (2026-11-30)

- `test_exchange_fault_matrix.py` (§19: 08–09, 11–13, 16–19, 22, 25–26, 28–29, 37–38).
- KuCoin `KuCoinPrivateWs.connect_via_bullet` + reconnect; `PortfolioRiskRegistry`; `telegram_bridge`.
- GUI `/system/performance`; L2 cancel audit rows; `test_telegram_bridge.py`; pytest **289** passed.

### Deepening pass (2026-11-30)

- vNext REDUCE/MOVE_STOP in `ExecutionManager` + tests.
- Entry zone vs live ticker gate; UNKNOWN reconcile on startup; portfolio exposure API.
- KuCoin account mode, hedge UNSUPPORTED, bullet-private helper; L3 policy doc.
- 13 additional §19 scenario tests; pytest **270** passed.

### Gap closure (2026-11-30)

- Emergency L2/L3 actions (`emergency/actions.py`), idempotent `emergency_triggers`.
- Position Guardian: qty mismatch audit, unprotected → L1 + optional L2 apply.
- Global UNKNOWN block, order transition audit, vNext dispatch (`signals/vnext.py`).
- KuCoin rate limit, capabilities, private WS helper; analytics `/api/analytics/summary`.
- Telegram full command surface + confirm flow; GUI `/system/positions`, `/system/signals`.
- `tests/test_mandatory_scenarios.py` (14 scenarios); `docs/SECRETS_AT_REST.md`.
- pytest **257** passed.

### Phases 1–6 (2026-11-30)

- Signal gateway: durable `signal_queue`, DLQ, webhook replay table, poller enqueue.
- SQLite migrations: risk weekly fields, `qty_decimal`/`price_decimal`, audit/regime/emergency/feedback tables.
- Risk: weekly loss cap, `max_portfolio_risk_pct`, audit log.
- Native `KuCoinAdapter` (CCXT fallback via `exchange.use_native_kucoin`).
- Execution: state enums, adapter lock, UNKNOWN persistence, reconcile gate, position guardian audit, MTB feedback outbox.
- Modes: `backtest`, `shadow` (+ `ShadowExchangeWrapper`, `BacktestBroker`).
- Emergency engine (L1–L3), market regime consumer.
- Telegram notifier (allowlist, confirm tokens), GUI `/system/*` pages, AI advisor (read-only).
- `docs/PRODUCTION_READINESS.md`. Pytest 243 passed.

### Phase 0 (2026-11-30)

- Added architecture and audit documentation: `ARCHITECTURE.md`, `AUDIT_REPORT.md`, `FEATURE_MATRIX.md`, `IMPLEMENTATION_PLAN.md`, `RISK_POLICY.md`, `SECURITY.md`, `TEST_REPORT.md`, `RUNBOOK.md`.
- Recorded pytest baseline: 227 passed, 0 failed.
- No production code changes in Phase 0 doc commit.

### Prior (0.1.0 — existing codebase)

- Execution-only MyTraderBot follower with paper default, 12 exchanges, GUI, MTB v2 client, webhook verification, SQLite persistence, risk limits, Bitunix native adapters.
