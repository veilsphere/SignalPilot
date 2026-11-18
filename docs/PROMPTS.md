# Cursor prompts — MyTraderBot execution-only follower

Use these prompts **in order** (Phase 0 → 6). Each prompt is self-contained: paste it as the sole instruction for that session, after the previous phase’s tests pass.

**Product in one sentence:** an open-source Python bot that **only** receives signals from [MyTraderBot](https://mytraderbot.online/en/docs/api) and executes/manages them on the exchange the user chooses with the user’s API keys.

**Non-goals (apply to every phase):**
- Do **not** analyze markets, download candles for signals, compute indicators, generate or transform trade direction, or embed any strategy logic.
- Do **not** add a strategy backtester, optimizer, walk-forward engine, or hyperopt.
- Filters may use **only** metadata the site provides (e.g. `id`, `strategy_id`, symbol, side, timeframe, score, status, timestamps, and any site-reported strategy/performance stats). Never compute win rate, RSI, or “signal quality” from market data.
- Position sizing, risk limits, SL/TP splitting, breakeven, trailing, time-stops, and close handling are **execution/risk controls**, not signal generation. They may use the signal’s own prices and the user’s config plus exchange fills/mark price — not homemade indicators.
- Testing is **unit tests + signal replay / paper simulation of the execution path**, not strategy backtesting.

Public API facts (verified 2026-11-09 without login; see `RESEARCH.md`):
- Docs: https://mytraderbot.online/en/docs/api
- Base: `https://mytraderbot.online/api/v1`
- Auth: `X-API-Key: mtb_live_…` (keys created in the user panel → API; shown once; max 3; default scope `read:signals`)
- Documented subscriber routes: `GET /ext/me`, `GET /ext/signals` (`only_open`, `symbol`, `limit`), `GET /ext/signals/{id}`, `GET /ext/journal`, `GET /ext/journal/stats`, `GET /ext/performance`
- ~60 requests/minute
- Plan gates and signal delay match the web app
- The API **does not place orders**
- No public OpenAPI file; no documented webhook/WebSocket/HMAC; signal JSON field list is **not** published on the docs page
- Unauthenticated `GET /api/v1/ext/signals` returns HTTP 401 `{"detail":"api_key_required"}`

Suggested repo name: `mtb-executor` (or `mytraderbot-executor`). License: MIT. Language: Python 3.11+.

---

## Phase 0 — Repository scaffold, architecture, and safety

```
You are building an open-source Python project: an EXECUTION-ONLY crypto trading bot.

Purpose
- Pull trading signals from MyTraderBot (https://mytraderbot.online) via its documented HTTP API.
- Open and manage positions on the exchange the user selects, using API keys the user provides.
- This bot is for the general public and will be published on GitHub.

HARD NON-GOALS (reject any code or dependency that does these)
- Do not analyze markets or candles to decide entries/exits.
- Do not compute technical indicators (RSI, EMA, Bollinger, MACD, ATR-as-signal, etc.).
- Do not generate, rank, or rewrite trade direction. Direction and levels come from the signal (and optional user overrides of HOW to execute those levels, never WHAT the market “should” do).
- Do not include a strategy engine, strategy plugins, optimizer, or historical strategy backtester.
- Filters may only inspect signal metadata and stats returned by MyTraderBot (strategy id, symbol, side, score, site-reported performance fields, timestamps, status). Never self-compute signal quality from price data.
- Allowed “smart” behavior is strictly execution: position sizing, risk caps, order lifecycle, SL/TP placement, split TPs, move SL to breakeven, trailing stop, time stop, and honoring site close/update events — using signal prices, user config, and exchange fill/position/mark data.

Architecture (implement the skeleton now; later phases fill the modules)
  mtb_executor/
    cli.py                 # argparse / typer entrypoints
    config.py              # load/validate YAML + env
    secrets.py             # env / optional OS keyring; redaction
    signals/
      client.py            # MyTraderBot HTTP client (Phase 1)
      models.py            # normalized Signal dataclass/pydantic
      filters.py           # metadata-only filters
    exchange/
      adapter.py           # CCXT wrapper (Phase 2)
      paper.py             # in-process paper broker
      capabilities.py      # per-venue feature flags
    risk/
      sizing.py            # Phase 3
      limits.py            # kill switches, caps
    execution/
      manager.py           # Phase 4 lifecycle
      idempotency.py       # clientOrderId + processed signal ids
      recovery.py          # restart reconcile
    notify/
      telegram.py          # Phase 5, optional
    storage/
      db.py                # sqlite
    logging_setup.py
  tests/                   # pytest; replay fixtures, no live keys
  configs/example.yaml
  .env.example
  README.md
  LICENSE                  # MIT
  DISCLAIMER.md
  pyproject.toml
  Dockerfile
  docker-compose.yml       # stub ok
  .gitignore               # must ignore .env, *.db, keys, logs, .venv

Default config MUST be the safest settings:
- mode: paper          # paper | testnet | live
- dry start: bot process comes up in state "stopped" until `start`
- sizing.mode: risk_pct
- sizing.risk_pct: 0.5   # 0.5% equity risked to the signal SL
- sizing.kelly_cap: 0.25 # unused until kelly mode; cap anyway
- leverage: 1
- margin_mode: isolated
- max_concurrent_positions: 3
- max_positions_per_symbol: 1
- daily_loss_limit_pct: 3
- max_drawdown_pct: 8    # from session / equity high-water; kill switch
- dca.enabled: false
- entry.type: limit      # or market; default limit at signal entry if provided, else skip
- entry.max_slippage_pct: 0.15
- entry.staleness_seconds: 300
- tp.split: even
- sl.move_to_breakeven_after_tp: 1   # after first TP fill; 0 = off
- sl.trailing.enabled: false
- time_stop_hours: 0     # 0 = off
- notifications: off
- exchanges enabled in schema: binance, bybit, okx, bitget, kucoin, gate
- market_type: usdt_swap | spot  (default usdt_swap only if user opts in later; example yaml should show BOTH but default comment "start on paper + spot or 1x isolated")

Safety requirements to implement now
1. Config schema (pydantic v2) with extra="forbid" so unknown keys fail fast.
2. Secrets loader: EXCHANGE_API_KEY, EXCHANGE_API_SECRET, EXCHANGE_PASSPHRASE (optional), EXCHANGE_UID (optional), MTB_API_KEY from environment or python-keyring. Never read secrets from the committed example yaml. If yaml contains a secret-looking field, refuse to start and tell the user to use env vars.
3. Logging filter that redacts anything matching key/secret/passphrase/token patterns and the raw MTB key prefix `mtb_live_`.
4. mode=live requires BOTH config.mode=="live" AND CLI `--i-understand-the-risks`. Otherwise refuse.
5. Single-instance lock (file lock next to the sqlite db). Second process exits with a clear error.
6. README must state: trade-only keys, no withdrawal permission, IP whitelist, paper first, you can lose money, not financial advice, site API does not place orders, this software places orders only when the user enables testnet/live.
7. DISCLAIMER.md: no warranty, execution can fail (partial fills, downtime, liquidations, clock issues), past site performance ≠ future results.

Acceptance criteria
- `python -m mtb_executor --help` works (even if subcommands are stubs).
- `pytest` has at least: config defaults are paper + dca off + low risk; secret redaction unit test; live mode without the flag is rejected; yaml with inline api_key is rejected.
- No indicator, candle-signal, or backtest module exists.
- README explains architecture and non-goals in plain English.
- CI-ready layout (src or package dir + pyproject extras: dev).
Do not implement the live HTTP client or CCXT orders in this phase beyond empty interfaces and docstrings.
```

---

## Phase 1 — MyTraderBot signal client

```
Continue the execution-only MyTraderBot follower (mtb_executor). Implement ONLY the signal client and metadata filters. Do not talk to exchanges. Do not compute indicators or generate signals.

Documented API (treat as source of truth; do not invent undocumented routes as required):
- Base URL configurable, default https://mytraderbot.online/api/v1
- Header: X-API-Key: <MTB_API_KEY>
- GET /ext/me
- GET /ext/signals  query: only_open (bool), symbol (optional), limit (int)
- GET /ext/signals/{id}
- GET /ext/journal , /ext/journal/stats , /ext/performance  (optional helpers; used later for site-reported stats filters if those payloads include them)
- Rate limit guidance from public docs: ~60 req/min. Client must token-bucket at ≤ 50/min by default (configurable).
- Plan delay and plan gates match the website; the client must surface HTTP 401/403 bodies (e.g. {"detail":"api_key_required"}) as typed errors, not crash.
- Do not call /lab/* .

Because the public docs page (https://mytraderbot.online/en/docs/api) does NOT publish the JSON schema, implement a tolerant Normalizer:

1. Fetch raw JSON and keep raw: dict on every Signal.
2. Map a NormalizedSignal pydantic model with OPTIONAL fields plus aliases (try common names, never require ones we have not seen):
   - id (required after normalize; try id, signal_id, uuid)
   - strategy_id (strategy_id, strategyId, strategy, strategy_name)
   - symbol (symbol, pair, ticker) — store both raw and a CCXT-ish hint later
   - side (side, direction, action) — normalize to long|short (map buy/long, sell/short)
   - entry (entry, entry_price, price) OR entry_zone: {low, high} / entry_low, entry_high / entries: list
   - sl (sl, stop, stop_loss, sl_price)
   - tps: list of {price, portion?} from tp, tps, take_profit, take_profits, targets, tp1/tp2/...
   - timeframe
   - score / quality if present (pass through; do not invent)
   - status (open, closed, cancelled, expired, unknown)
   - created_at, updated_at, expires_at (parse ISO8601 if present)
   - close_reason if present
   - site_stats: optional nested dict if the payload or /ext/performance provides per-strategy WR, PF, trade count — store only what the API returned
3. If `id` cannot be resolved, drop the row and log an error; never invent an id.
4. Unit-test the mapper against several fixture JSON files under tests/fixtures/signals/ covering: single TP, multiple TPs, entry zone, missing optional fields, unexpected extra fields (must not crash).

Polling loop (library API + CLI `mtb-executor signals poll --once` and `--watch`)
- Poll GET /ext/signals?only_open=true&limit=...
- Optionally refresh each new id via GET /ext/signals/{id} if list payloads look truncated (heuristic: missing sl/tps).
- Deduplicate on NormalizedSignal.id using sqlite table processed_signals (first_seen_at, last_seen_at, last_status, raw_hash).
- Emit an internal event bus / callback: SignalOpened, SignalUpdated (raw_hash or status changed), SignalDisappearedFromOpenList (treated as a *inferred* close ONLY when config.signals.infer_close_when_missing=true, default true, because the public API does not document push close events). Inferred closes must be logged as inferred, not as an explicit site close, until Phase S exists.
- Honor Retry-After and back off on 429.
- Configurable poll_interval_seconds default 15 (≥ 5). Combined with the 50/min cap.
- Webhook receiver: implement a OPTIONAL local HTTP server `mtb-executor webhook` that accepts POST /hooks/mtb with JSON body. Verify optional HMAC header if SIGNING_SECRET is set (HMAC-SHA256 of timestamp + "." + raw body, constant-time compare; reject if |now-ts| > 300s). This is so the bot is ready when the site adds webhooks (see Phase S). Until then, document it as unused. Do not require a webhook for MVP.

Metadata filters (signals/filters.py) — MUST NOT use market data
Allow config:
  signals:
    strategy_allow: []    # empty = all
    strategy_deny: []
    symbol_allow: []
    symbol_deny: []
    side_allow: [long, short]
    min_score: null       # only if signal.score is present; otherwise do not filter
    min_site_win_rate: null  # only if site_stats.win_rate (or documented field) is present
    min_site_trades: null
    min_site_profit_factor: null
    require_sl: true
    require_at_least_one_tp: true
    max_age_seconds: 300  # vs created_at if present; if created_at missing, do not apply age filter besides first-seen
A signal failing a filter is recorded as skipped with a reason code; it is not retried unless the payload changes.

CLI
- `mtb-executor doctor` calls GET /ext/me (if key present) and prints plan/account summary without secrets.
- `mtb-executor signals list --open` pretty-prints normalized signals (redact nothing about prices; there are no secrets in signals).

Acceptance criteria
- All HTTP calls go through a single client with timeout, User-Agent `mtb-executor/<version>`, and rate limiter.
- Tests use respx or pytest-httpx; no real network in CI.
- Fixtures prove mapper tolerance and filter behavior including “field absent ⇒ filter not applied” for score/WR.
- No CCXT trading in this phase.
- README section: how to create a panel API key (Pro/VIP, read:signals), never paste the key into chat/git, polling vs future webhook.
```

---

## Phase 2 — Exchange layer (CCXT) with paper / testnet / live

```
Continue mtb_executor. Implement the exchange adapter only. Still no strategy logic, no candles-for-signals, no backtester.

Use ccxt (enableRateLimit=True). One long-lived exchange instance per process.

Modes
1. paper (DEFAULT): do not send private order/cancel endpoints. Maintain an in-memory/sqlite paper account (starting_balance_usdt configurable, default 10000). Marks fills using public fetch_ticker last/bid/ask when available; if public fetch fails, paper can still fill at the signal price with a warning (deterministic tests should inject a fake ticker). Paper must model: market fill at ask/bid +/- slippage cap reject; limit fill when ticker crosses; partial fills optional (default off in paper for simplicity, but interface allows them).
2. testnet: exchange.set_sandbox_mode(True) ONLY after verifying the exchange object actually has a sandbox/test URL. If not, refuse with a clear error naming the venue. Never silently hit production.
3. live: real endpoints. Still requires --i-understand-the-risks as in Phase 0.

Venues to implement behind a capability table (capabilities.py): binance, bybit, okx, bitget, kucoin, gate.
For each: spot and usdt_swap (unified swap symbol like BTC/USDT:USDT). Feature flags researched at runtime via exchange.has plus a checked-in YAML override:
- sandbox_supported
- set_leverage / set_margin_mode / set_position_mode
- fetch_positions
- reduce_only
- attached_sl_tp (stopLossPrice/takeProfitPrice or equivalent)
- native_oco_or_bracket
- fetch_api_permissions (if any)
If a flag is false, the adapter must degrade explicitly:
- no reduce_only ⇒ refuse to open live/testnet derivatives (fail closed) unless user sets execution.allow_unprotected_spot_exits=true AND market_type==spot (spot exits can be regular sells). For swaps, fail closed; do not open a live futures position we cannot protect.
- no set_leverage ⇒ leave exchange default only if requested leverage == 1; otherwise fail closed.
- no sandbox ⇒ testnet mode errors.

Core adapter methods (sync is fine; async optional extra)
- connect() / load_markets() / sync_time() (adjustForTimeDifference if supported)
- fetch_balance_quote()
- fetch_position(symbol)
- fetch_ticker(symbol)
- create_order(..., client_order_id=)
- fetch_order / fetch_open_orders
- cancel_order / cancel_orders_for_client_prefix
- set_leverage_and_margin(symbol, leverage, margin_mode)
- place_protective_stop(symbol, side, amount, stop_price, client_order_id)  # reduce-only when swap
- place_take_profit(...)
- amount_to_precision / price_to_precision wrappers that ALSO enforce min amount and min notional; return a Result type (ok / reject_reason)

Idempotency
- clientOrderId = deterministic slug: mtb{signal_id_short}{leg}{n} sanitized to each venue’s charset/length. Persist mapping in sqlite.
- create_order: on network timeout, fetch by clientOrderId (or open orders) BEFORE retrying. Never double-send blindly.

Permissions warning
- After connect in testnet/live, try to detect withdrawal/transfer permission (Binance account API, etc.). If detected, print a loud error and refuse to trade. If undetectable, print a checklist and require config.exchange.i_confirm_no_withdrawal_permission: true for live.

Acceptance criteria
- Unit tests with a fake exchange stub: precision reject below min notional; timeout-then-reconcile does not duplicate; sandbox refusal for a mocked venue without sandbox URLs; paper fill/reject on slippage.
- `mtb-executor doctor` now also (optional --exchange) loads markets and prints capabilities, not keys.
- No order is placed unless mode in {testnet, live} AND process state is running (running comes in Phase 4; for now adapter methods may be called from tests only).
- Document per-venue notes in README (IP whitelist, passphrase for OKX/Bitget/KuCoin, UID if needed).
```

---

## Phase 3 — Risk and money management (user config only)

```
Continue mtb_executor. Implement sizing and account-level risk limits. Do not generate signals. Do not use indicators. Inputs are: NormalizedSignal levels, user config, and account/position state from the adapter (equity, average entry, position size).

Sizing modes (config.sizing.mode)
1. fixed_usdt: quote notional = fixed_usdt (then apply leverage rules below)
2. pct_equity: notional = equity * pct_equity
3. risk_pct (DEFAULT): risk_amount = equity * risk_pct; stop_distance = |entry_ref - sl| / entry_ref; qty such that (qty * entry_ref * stop_distance) ≈ risk_amount for linear USDT-M / spot. If sl missing, reject (require_sl already default true). If stop_distance <= 0 or insane (e.g. > 50%), reject.
4. kelly_capped: ONLY if the signal carries site_stats with usable win_rate and payoff (e.g. site-reported PF or average win/loss). Compute a crude Kelly fraction and cap at sizing.kelly_cap (default 0.25) and also cap at sizing.risk_pct as a ceiling. If stats are missing, refuse this mode at startup (do not silently invent p).
All modes then:
- apply max_notional_usdt cap if set
- apply leverage: position notional vs margin; default leverage 1
- round via adapter precision helpers; if rounded qty is zero or below min notional, skip with reason undersized

Account / book limits (checked BEFORE every new entry; also checked on a timer)
- max_concurrent_positions
- max_positions_per_symbol
- max_total_notional_usdt (optional)
- daily_loss_limit_pct: if realized+unrealized session PnL <= -limit, KILL SWITCH: cancel open entry orders, do not open new trades, optionally flatten if config.risk.flatten_on_kill=false by DEFAULT (safer is stop-new-entries but leave managed exits working). Implement two levels:
    risk.on_daily_limit: stop_new | flatten
    default stop_new
- max_drawdown_pct from equity high-water (persisted): same kill switch
- cooldown_seconds_after_sl: default 0; if set, do not enter the same symbol until cooldown elapses after an SL fill
- deny opening if existing position on symbol conflicts (unless max_positions_per_symbol allows and config says so)

Entry reference price
- For market: current ticker (respect max_slippage_pct vs signal entry if signal entry exists; if slippage exceeded, skip)
- For limit: signal entry or zone low/high (long buys at zone low or listed entries; short sells at zone high). If only a single entry price, use it.
- Staleness: if now - signal.created_at > entry.staleness_seconds, skip (created_at missing: use first_seen_at from sqlite)

DCA / extra adds: config.dca.enabled default false. If false, ignore any additional entry levels after the first fill except to cancel unfilled entry legs when policy says so. Do not implement martingale.

Kill switch must be persisted (risk_state table) so a restart does not immediately reopen.

Acceptance criteria
- Pure unit tests with numeric examples for each sizing mode (spot and linear swap).
- Tests: missing SL ⇒ reject; missing stats ⇒ kelly mode cannot start; kill switch blocks new entries and survives restart.
- No market-data indicator code.
```

---

## Phase 4 — Order / position lifecycle and recovery

```
Continue mtb_executor. Implement the execution manager that turns an accepted NormalizedSignal into exchange orders and keeps them consistent across restarts. EXECUTION ONLY.

Happy path
1. Accept SignalOpened after filters + risk checks.
2. Place entry order(s):
   - market or limit as configured
   - multiple entry prices if the signal provides an entry list/zone AND config.entry.use_all_entry_levels=true (default false: use a single representative entry)
3. On fill (full or partial):
   - size protective orders from ACTUAL filled quantity
   - place stop-loss immediately (reduce-only on swap). If SL placement fails, retry with backoff; if still failing, attempt to flatten the position and alert — never leave a live swap position without a stop for more than config.execution.unprotected_timeout_seconds (default 10) without alerting.
   - place take-profit orders splitting filled qty according to config.tp.split:
       even | first_heavy (50% first TP, rest even) | custom list of portions
     Portions must sum to 1.0 ± 1e-9. If the signal has one TP, 100% there. If signal has no TP and require_at_least_one_tp, the signal should already have been filtered; still guard.
4. Manage:
   - On first (or Nth) TP fill: if sl.move_to_breakeven_after_tp = N, move SL to average entry (plus optional be_offset_pct default 0 to cover fees). Cancel/replace the stop. Breakeven uses filled entry average, not unfilled working entries (Cornix rule).
   - Trailing (if enabled): trigger after a configured TP index or R-multiple; trail by percent below high-water (long) / above low-water (short) using mark/last. Default off.
   - Time stop: if time_stop_hours > 0 and position still open, market-reduce and cancel remaining legs.
   - Site close: on SignalUpdated status in {closed,cancelled,expired} OR inferred disappearance if enabled: cancel unfilled entries; if config.exits.honor_site_close=true (default true) close remaining position reduce-only and cancel TP/SL.
5. Terminal state: record trade result locally (not a strategy backtest): signal id, sizes, fees if known, reason (tp, sl, trail, time, site_close, kill, error).

Idempotency and recovery (critical)
- sqlite tables: signals, orders (client_order_id, exchange_order_id, leg, status, qty, filled), positions, events
- On every startup: acquire lock, load rows, fetch open orders + positions from exchange (or paper broker), reconcile:
    * local open + exchange missing → query by clientOrderId; if truly missing, mark unknown and alert; do not blindly re-create market entries
    * exchange position without local row → “orphaned” alert; do not take over unless config.recovery.adopt_orphans=true (default false)
    * position without stop → place stop immediately using last known signal sl or config.recovery.fallback_sl_pct (default null = flatten if live swap)
- Crash between entry fill and SL: recovery path must cover this (write a test that simulates it).
- Partial fills: remaining TP/SL quantities always match remaining position (reconcile loop every tick, default 2s paper / 3s live).

Process states: stopped | running | paused | killed
- Start in stopped (Phase 0).
- paused: manage existing protective orders / exits but do not open new signals.
- killed: kill switch.

Do not implement DCA scale-in unless dca.enabled (still default false). If enabled later, adds must respect remaining risk budget; not required for MVP beyond refusing when disabled.

Acceptance criteria
- Replay tests: feed a sequence of NormalizedSignal events + canned tickers into paper mode and assert order transitions for:
    (a) long, 3 TPs even split, BE after TP1
    (b) stale signal skipped
    (c) inferred close flattens remainder
    (d) process restart after entry filled, SL missing → SL placed
    (e) create_order timeout does not double entry
    (f) daily loss kill switch stops new entries
- No indicator lookbacks. Mark price may be used only for trailing/time/slippage/fill simulation.
```

---

## Phase 5 — UX: CLI, config wizard, optional Telegram, optional dashboard, Docker

```
Continue mtb_executor. Add user-facing plumbing. No strategy tools.

CLI (typer or argparse)
- mtb-executor init          # interactive wizard
- mtb-executor doctor        # MTB key, exchange capabilities, permissions checklist, lock file, db path
- mtb-executor start         # runs until SIGINT; refuses live without --i-understand-the-risks
- mtb-executor status        # open positions, working orders, last signals, mode, kill-switch
- mtb-executor pause | resume | stop
- mtb-executor signals list
- mtb-executor paper reset   # only in paper

Wizard (init)
- Prompts: MTB API key (input hidden, saved to env file 0600 or keyring — never echo), exchange name, market type, mode (default paper), sizing mode, risk_pct, leverage (warn if >1), daily loss, symbol/strategy allow lists (optional).
- Writes configs/local.yaml WITHOUT secrets and .env with 0600 permissions.
- Prints the withdrawal-permission warning every time.

Telegram (optional, off by default)
- Bot token + allowed chat id list (ignore other chats).
- Notify: new signal accepted/skipped (reason), fills, SL/TP, BE move, kill switch, unprotected position, errors.
- Commands: /status /pause /resume /kill (flatten+stop_new) — only from allowed chat ids.
- Never include API keys or .env contents in messages.

Optional local dashboard
- Read-only FastAPI or Starlette on 127.0.0.1 (default; bind 0.0.0.0 only if explicitly configured).
- Shows mode, equity (paper or fetched), open trades, last 50 events.
- No secret fields. No trade-entry form that would become a discretionary terminal in v1 (keep read-only to stay execution-follower).

Docker
- Dockerfile (non-root user), docker-compose mounting ./configs and a volume for sqlite, env_file: .env
- Compose should not publish the dashboard port to the world by default.

Docs
- README: 5-minute paper walkthrough using a recorded fixture replay (no need for a real MTB key in CI).
- SECURITY.md: key permissions, IP whitelist, redaction, bind addresses.
- Re-state non-goals so contributors do not add indicator strategies.

Acceptance criteria
- Wizard dry-run in tests (scripted stdin or non-interactive flags).
- Telegram parser unit tests (authz: unknown chat ignored).
- docker build succeeds (CI may only compile-check if docker-in-docker is unavailable — then document).
- Default command in compose: paper mode, state stopped until start? Prefer compose running `start` in paper only.
```

---

## Phase 6 — Testing (signal replay), CI, docs, license, security hardening

```
Finish mtb_executor for a public GitHub release. This is NOT a strategy backtester.

Testing
- Expand pytest coverage of mapper, filters, sizing, paper lifecycle, recovery, kill switch, redaction.
- Add `mtb-executor replay tests/fixtures/replays/sample_day.json` that feeds recorded NormalizedSignal events (and optional ticker prints) through paper execution and writes a journal JSON. This validates the execution path only. Do not compute strategy performance metrics as “edge proof”. A simple execution summary (fills, skips, reasons) is enough.
- Use recorded HTTP fixtures for /ext/signals so CI never needs a live key.
- Fail CI if git grep finds a likely secret pattern or if .env is tracked.

CI (GitHub Actions)
- lint (ruff), typecheck (mypy or pyright on the package), pytest, ruff format check.
- Matrix: python 3.11 and 3.12.

Docs to complete
- README.md (features, non-goals, install, paper first, config reference, exchanges, disclaimer link)
- CONFIG.md (every key, defaults, safest defaults called out)
- SECURITY.md
- DISCLAIMER.md
- CONTRIBUTING.md (do not add strategies/indicators)
- LICENSE MIT
- Changelog

Security pass
- Review logs and exception traces for secret leakage.
- Ensure file permissions documented.
- Add a startup banner in live mode that prints venue, account UID/email if available (not keys), leverage, risk_pct, and requires the extra flag.

Release hygiene
- pyproject version, console_scripts entry point.
- Depend on a pinned ccxt minimum version, note that exchange APIs change.

Acceptance criteria
- Fresh clone + `pip install -e .[dev]` + `pytest` green without any API keys.
- README can be followed to paper-replay without an exchange account.
- Grep the tree: no ta-lib, pandas-ta, backtesting.py, jesse, freqtrade strategy copies, or indicator modules.
```

---

## Phase S — Separate prompt: add a proper public signal contract on the MyTraderBot site

Use this in the **site** repository (not the executor repo). The follower can ship against today’s polling API; this phase makes consumption reliable for all open-source clients.

```
Add a versioned, documented subscriber Signal API to MyTraderBot without changing trading semantics of existing pages.

Context (already true in production as of public docs https://mytraderbot.online/en/docs/api):
- Base https://mytraderbot.online/api/v1
- X-API-Key (mtb_live_…) with scope read:signals
- GET /ext/me, /ext/signals, /ext/signals/{id}, /ext/journal, /ext/journal/stats, /ext/performance
- ~60 req/min, max 3 keys, keys shown once
- API does not place orders; plan delay matches the website

Do the following:

1) Publish an OpenAPI document at a public URL (e.g. /en/docs/api and /api/v1/ext/openapi.json) describing the exact JSON for signals.

2) Freeze a Signal schema (compatible aliases allowed but document canonical names):
   id: string (stable, unique)
   strategy_id: string
   strategy_name: string | null
   symbol: string          # e.g. BTCUSDT — document the exact format
   side: "long" | "short"
   timeframe: string | null
   entry: number | null
   entry_zone: {low: number, high: number} | null
   entries: number[] | null
   sl: number | null
   tps: {id: string, price: number, portion: number | null}[]
   score: number | null
   status: "open" | "closed" | "cancelled" | "expired"
   close_reason: "tp" | "sl" | "manual" | "expired" | "replaced" | null
   created_at, updated_at, expires_at: ISO-8601 UTC
   closed_at: ISO-8601 | null
   stats: {           # optional, site-computed, for client filters ONLY
     strategy_win_rate: number | null,
     strategy_profit_factor: number | null,
     strategy_closed_trades: number | null,
     window: string | null
   }

3) List endpoint improvements (keep existing query params working):
   GET /ext/signals?only_open=&symbol=&limit=&since=&cursor=
   Return {items, next_cursor, server_time}
   Add GET /ext/signals?updated_since= for incremental sync.

4) Explicit events for followers:
   - Polling: clients can detect close via status or absence from only_open (document this).
   - Webhook (opt-in per API key): user registers HTTPS URL in the panel.
     POST events: signal.created, signal.updated, signal.target_hit, signal.closed, signal.cancelled
     Header: X-MTB-Signature: t=<unix>,v1=<hex hmac-sha256 of "t.body" with per-key signing secret>
     Timestamp skew > 300s rejected by well-behaved clients (document it).
     Deliveries: at least once, retry with backoff, store last 100 delivery attempts, panel “send test”.
   - Optional WebSocket /ext/ws?token= for the same events (nice-to-have).

5) HMAC is for webhooks (site → user). Inbound API can remain X-API-Key; document rate limits and 401 bodies (`api_key_required`).

6) Do not expose lab/admin routes via subscriber keys. Keep read-only. Do not add order-placement endpoints to the site API.

7) Update /en/docs/api with copy-paste curl examples and a sample payload. Mention that official open-source executor bots should poll /ext/signals and optionally receive webhooks; they never need withdrawal-capable exchange keys on the site (the site never takes exchange keys).

Acceptance criteria
- OpenAPI validates; example payload round-trips.
- A newly created Pro/VIP key with read:signals can list signals and register a webhook in staging.
- Existing /ext/signals query params remain backward compatible.
- No change to exchange custody: still no order placement by the site.
```

---

## How to use these prompts

1. Create an empty public GitHub repo, paste Phase 0 into Cursor, merge when acceptance criteria pass.
2. Repeat for Phases 1–6 on feature branches.
3. Run Phase S on the MyTraderBot website repo when you want push events and a frozen schema (the executor remains usable with polling until then).
4. If a later session proposes indicators, candle strategies, or a research backtester, reject it — that contradicts the product.
