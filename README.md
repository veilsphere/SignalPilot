# SignalPilot

**Execution-only** open-source Python bot: receive trading signals from
[MyTraderBot](https://mytraderbot.online/en/docs/api) and open/manage positions on
the exchange **you** choose with **your** API keys.

MyTraderBot’s public API does **not** place orders. SignalPilot places orders
only when you enable `testnet` or `live` (default is **paper**).

> Not financial advice. You can lose money. See [DISCLAIMER.md](DISCLAIMER.md).

Source: [github.com/veilsphere/SignalPilot](https://github.com/veilsphere/SignalPilot)
([MIT](LICENSE) license). This is not a production-ready or unattended live
trading system. The default mode is **paper**.

## Quick start (no coding)

Local web dashboard — default **paper** mode (no real orders until you change mode).
The same UI is the **paper user panel**: overview, positions, signals, performance,
health, and emergency (start/stop/kill) work without API keys; exchange setup is optional.
UI language defaults to **English**; the header switcher also supports
fa, ar, tr, ru, de, es, fr, zh, pt, ja, ko (same set as mytraderbot.online).
Persian/Arabic use RTL layout. Choice is remembered in a cookie; first visit
follows `Accept-Language`, then falls back to English.

### Get the code

```bash
git clone https://github.com/veilsphere/SignalPilot.git
cd SignalPilot
```

### Update / Install

Already cloned (any machine Ali updates from GitHub):

```bash
git pull && bash scripts/update.sh
```

Windows PowerShell: `git pull; .\scripts\update.ps1`

Fresh install one-liner (Linux/macOS):

```bash
git clone https://github.com/veilsphere/SignalPilot.git && cd SignalPilot && bash scripts/update.sh --skip-restart && ./run.sh
```

`scripts/update.sh` / `update.ps1` fetch the current branch, install the package, clamp old risk YAML to factory safe caps (with backup), run quick tests, then restart systemd `signalpilot-trader`, docker compose, or print a plain `./run.sh` hint. They never touch `.env` secrets and never close positions — on restart the worker re-adopts open positions and existing SL/TP.

**Risk guards (fail-closed, zero manual config):** deny strategy `154`; max 5 open / 2 per strategy / 2 entries per hour / 2 correlated alts; `risk_pct` 1%; stop distance ≤ 6%; daily loss 3%; drawdown 10%; losing streak 3 / 12h. `follow_api` cannot bypass strategy or portfolio guards. Loosening past these caps requires `risk.allow_unsafe_override: true` (loud WARNING every start).

### Linux / macOS desktop

```bash
./run.sh
```

Opens `http://127.0.0.1:8765/`. Use **Setup** for exchange (including LBank /
Toobit / Bitunix / MEXC / XT / WEEX), spot/futures, and API keys. Keys go into
`.env` with restricted permissions and are only shown masked afterward.

### Windows

- Double-click `run.bat`, or in PowerShell: `.\run.ps1`
- Then open `http://127.0.0.1:8765/`

### Server / Docker

```bash
# Ubuntu/Debian (systemd on 127.0.0.1:8765)
sudo bash install_server.sh

# or Docker — port published on host loopback only
docker compose up -d --build
```

When updating an existing `/opt/signalpilot` tree, always
`chown -R signalpilot:signalpilot /opt/signalpilot` after rsync (then
`chmod 600 .env`). `rsync -a` preserves the desktop uid, and the GUI service
runs as `signalpilot`; without the chown, saving Setup returns HTTP 500.
Do not overwrite `.env`, `data/`, or `configs/local.yaml`. See `RUNBOOK.md`.

Re-running `install_server.sh` does **not** stop a running
`signalpilot-trader.service`. It only disables the unit without `--now`
(clears the boot symlink) and prints a warning if the trader is already
active. First-time LIVE still requires the dashboard or CLI arm file;
ordinary Stop does not delete `data/live_start_armed`.

From a laptop via SSH tunnel:

```bash
ssh -L 8765:127.0.0.1:8765 USER@SERVER
# then http://127.0.0.1:8765/
```

### Dashboard login

The dashboard always requires a login, including on `127.0.0.1`. There is **no
default password**.

- Username is `admin`.
- On first visit, set the admin password (at least 8 characters, confirmed).
- To change or reset it later, run `signalpilot set-gui-password` on the
  machine (you will be prompted; do not pass the password on the command line).
- The GUI binds **127.0.0.1** by default. Do **not** expose it on `0.0.0.0`
  (or otherwise on the public internet) without HTTPS and a hardened reverse
  proxy, plus firewall rules. Prefer an SSH tunnel. A login page alone does
  **not** make a public bind safe.

CLI equivalent: `signalpilot gui` · optional one-file binary:
`packaging/signalpilot-gui.spec` (build on the same OS you will run).

### Dashboard i18n note

English (`signalpilot/gui/locales/en.json`) is the source catalog and fallback.
CI fails if any locale is missing keys. Translations for ar/tr/ru/de/es/fr/zh/pt/ja/ko
are **machine-assisted** and should be reviewed by native speakers (especially
trading terms: stop-loss, take-profit, reduce-only, leverage). fa was curated
alongside the product; still welcome corrections via PR.

---

## شروع سریع (بدون برنامه‌نویسی)

داشبورد وب محلی — پیش‌فرض **کاغذی (paper)**، بدون سفارش واقعی تا خودتان حالت را عوض کنید.
زبان پیش‌فرض **انگلیسی** است؛ از منوی زبان می‌توانید فارسی و زبان‌های دیگر را انتخاب کنید
(راست‌به‌چپ برای فارسی و عربی).

### دریافت کد

```bash
git clone https://github.com/veilsphere/SignalPilot.git
cd SignalPilot
```

### دسکتاپ لینوکس / مک

```bash
./run.sh
```

مرورگر روی `http://127.0.0.1:8765/` باز می‌شود. از منوی **راه‌اندازی** صرافی
(شامل LBank / Toobit / Bitunix / MEXC / XT / WEEX)، اسپات/فیوچرز و کلیدها را وارد کنید.
کلیدها در `.env` با دسترسی محدود ذخیره می‌شوند و دوباره کامل نشان داده نمی‌شوند.

### ویندوز

- دوبار کلیک روی `run.bat`، یا در PowerShell: `.\run.ps1`
- سپس `http://127.0.0.1:8765/`

### سرور / Docker

```bash
# Ubuntu/Debian (systemd روی 127.0.0.1:8765)
sudo bash install_server.sh

# یا Docker — پورت فقط روی لوکال‌هاست میزبان
docker compose up -d --build
```

برای به‌روزرسانی درخت موجود در `/opt/signalpilot`، بعد از rsync حتماً
`chown -R signalpilot:signalpilot /opt/signalpilot` و سپس `chmod 600 .env`
را اجرا کنید. `rsync -a` مالکیت کاربر دسکتاپ را نگه می‌دارد و سرویس GUI با
کاربر `signalpilot` اجرا می‌شود؛ بدون این chown، ذخیرهٔ صفحهٔ راه‌اندازی
خطای HTTP 500 می‌دهد. `.env`، `data/` و `configs/local.yaml` را بازنویسی
نکنید. جزئیات در `RUNBOOK.md`.

اجرای دوبارهٔ `install_server.sh` یک `signalpilot-trader.service` در حال
اجرا را **متوقف نمی‌کند**. فقط واحد را بدون `--now` غیرفعال می‌کند (پیوند
راه‌اندازی را پاک می‌کند) و اگر کارگر فعال باشد هشدار می‌دهد. اولین ورود به
حالت زنده همچنان به فایل مسلح‌سازی از داشبورد یا CLI نیاز دارد؛ توقف معمولی
`data/live_start_armed` را حذف نمی‌کند.

از لپ‌تاپ با تونل SSH:

```bash
ssh -L 8765:127.0.0.1:8765 USER@SERVER
# سپس http://127.0.0.1:8765/
```

### ورود به داشبورد

داشبورد همیشه صفحهٔ ورود دارد، حتی روی `127.0.0.1`. **رمز پیش‌فرض وجود ندارد.**

- نام کاربری `admin` است.
- در اولین بازدید، رمز ادمین را بسازید (حداقل ۸ نویسه، با تکرار برای تأیید).
- برای تغییر یا بازنشانی رمز، روی همان سیستم `signalpilot set-gui-password` را
  اجرا کنید (رمز را در خط فرمان ننویسید؛ برنامه آن را می‌پرسد).
- پیش‌فرض اتصال GUI روی **127.0.0.1** است. داشبورد را بدون HTTPS و یک پروکسی معکوس امن
  (و فایروال) روی `0.0.0.0` یا اینترنت عمومی باز نکنید. تونل SSH
  را ترجیح بدهید. صفحهٔ ورود به‌تنهایی برای bind عمومی کافی نیست.

دستور معادل: `signalpilot gui` · ساخت باینری تک‌فایل: `packaging/signalpilot-gui.spec` (فقط روی همان سیستم‌عامل بسازید).

---

## Non-goals

SignalPilot will **not**:

- Analyze markets or download candles to decide entries/exits
- Compute indicators (RSI, EMA, MACD, Bollinger, etc.)
- Generate, rank, or rewrite trade direction
- Ship a strategy engine, optimizer, or historical strategy backtester

Filters may use **only** metadata the site provides (strategy id, symbol, side,
score, site-reported stats, timestamps, status). Position sizing, risk limits,
SL/TP management, breakeven, trailing, and time-stops are **execution/risk
controls**, not signal generation.

## Architecture

```
signalpilot/
  cli.py              # typer entrypoints (incl. `gui`)
  config.py           # YAML + pydantic v2 (extra=forbid)
  secrets.py          # SIGNALPILOT_* env / optional keyring
  gui/                # local FastAPI + HTML/HTMX dashboard (i18n locales/)
  signals/            # MyTraderBot client + metadata filters (Phase 1)
  exchange/           # CCXT + paper + native Bitunix (Phase 2)
  risk/               # sizing + kill switches (Phase 3)
  execution/          # order lifecycle + recovery (Phase 4)
  notify/             # optional Telegram (Phase 5)
  storage/            # sqlite
```

## Safety defaults

| Setting | Default |
| --- | --- |
| `mode` | `paper` |
| process state | `stopped` until start |
| `sizing.mode` | `risk_pct`, sized per signal by account risk (default **1.0%**, clamp 0.25–2.0%) |
| max total open risk | **6.0%** of equity (`SIGNALPILOT_MAX_TOTAL_OPEN_RISK_PCT`) |
| `leverage` | `1` |
| `dca.enabled` | `false` |
| `notifications` | off |
| live trading | requires `mode: live` **and** `--i-understand-the-risks` |

Secrets live in environment variables (`SIGNALPILOT_MTB_API_KEY`,
`SIGNALPILOT_EXCHANGE_API_KEY`, …) or the OS keyring — **never** in YAML. Inline
secret fields in config cause a hard refuse-to-start.

## Quick start (developers)

Prefer the non-developer Quick start above. From a checkout:

```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev,exchange]"

signalpilot gui             # http://127.0.0.1:8765/
signalpilot doctor
pytest
```

Copy [configs/example.yaml](configs/example.yaml) and [.env.example](.env.example).
Do not paste API keys into chat or git.

### PyInstaller (optional)

Build **on the same OS** you will run:

```bash
pip install pyinstaller
pip install -e ".[exchange]"
pyinstaller packaging/signalpilot-gui.spec
# → dist/signalpilot-gui[.exe]
```

### MyTraderBot API key (Phase 1)

1. In the MyTraderBot panel, open **API** and create a key (Pro/VIP; scope `read:signals`).
2. The key is shown **once** (prefix `mtb_live_…`). Store it in `.env` as
   `SIGNALPILOT_MTB_API_KEY` (chmod 600) or the OS keyring — **never** in YAML, chat, or git.
3. MVP path is **polling** (`signalpilot signals poll --once` / `--watch`). An optional
   local webhook receiver (`signalpilot webhook`) is ready for a future site push
   contract; it is unused until the site adds webhooks (see [docs/RESEARCH.md](docs/RESEARCH.md)).
4. `signalpilot doctor` calls `GET /ext/me` when a key is present and prints a
   redacted plan/account summary.
5. `signalpilot signals list --open` pretty-prints normalized signals.

### Position sizing (per-strategy account risk)

MyTraderBot v2.2 also exposes `account_risk_frac`, `position_notional_pct`, `rank`,
`planned_rr`, and `risk_level`. `rank` affects poll/queue order only (never size).
`position_notional_pct` can only **cap** notional downward when `signals.follow_api` is on.

Each signal carries `account_risk_pct` (percent points of equity to lose at the stop;
0.75 means 0.75%). The payload's own `risk_pct` is the **stop distance** and is never
used for account-risk sizing.

```
effective_stop = |entry - initial_stop| / entry + 2*fee (0.1%/side) + slippage (0.05%)
notional       = equity * account_risk_pct/100 / effective_stop
qty            = notional / entry          (rounded DOWN to the exchange step)
margin         = notional / leverage       (leverage never changes risk)
```

Risk % resolution (default / non-follow path): `SIGNALPILOT_RISK_OVERRIDES` (by
strategy_id) > signal `account_risk_pct` > `SIGNALPILOT_DEFAULT_RISK_PCT`, then clamped
to `[MIN, MAX]`.

With **`signals.follow_api` on**, clamp order is: (1) strict parse of API
`account_risk_pct` / `account_risk_frac` (disagreeing values are dropped), (2) per-trade
risk to the tightest of API (or default), `SIGNALPILOT_MAX_RISK_PCT`, and
`config.sizing.risk_pct` when > 0, (3) notional from risk / effective stop, (4) cap
notional down to API `position_notional_pct` when valid and tighter, (5) remaining
portfolio open-risk cap and exchange minimums. Never size up past local caps.

All variables are listed in [.env.example](.env.example); malformed values stop startup
instead of being ignored.

`.env` is loaded automatically at startup (`./.env`, or the path in `SIGNALPILOT_ENV_FILE`; set it
empty to disable). Only `SIGNALPILOT_*` keys are read and variables already set in the real
environment are never overridden. Startup logs the active overrides (`strategy_id:pct` only).

Safety: a new entry is skipped (with a logged reason) when it would push summed open risk
above `SIGNALPILOT_MAX_TOTAL_OPEN_RISK_PCT`, when the rounded size is below the exchange
minimum amount/cost, when the stop is missing or on the wrong side, or when margin would
exceed equity. Size is computed once at entry; partial closes are fractions of that size
(open risk shrinks with the size left). Moving the stop to breakeven sets that trade's open
risk to 0. Paper, testnet and live run the same sizing code; paper stays the default.

### Mirroring site closes (exits)

When MyTraderBot closes a signal (TP then close, SL, manual close, cancel, expiry),
SignalPilot closes what is left of **that signal's** trade on the exchange:
cancel unfilled entries → reduce-only market close of the remaining size → cancel
its SL/TP. If the close order fails, SL/TP stay in place and the close is retried
with backoff (30s doubling, max 10 min). A signal the site closed before we
entered is never entered.

- Only an explicit API status (`closed` / `cancelled` / `expired`, or `closed_at`)
  counts. A failed or empty poll, an outage, or a signal missing from the open list
  never closes a trade; a missing signal is re-checked with `GET /ext/signals/{id}`.
- The closed status must be seen on `exits.close_confirm_polls` separate polls
  (default 2). If the site reopens the signal in between, nothing happens.
- Per signal: several signals on one symbol are closed separately, and never by
  more than the exchange position holds.
- State is stored in the `site_close_mirror` table (survives restarts, idempotent);
  each close is audited as `mirrored_source_close` and sent to Telegram when
  notifications are on. It also runs while new entries are halted (stop-all/pause).
- No extra load: it reuses the normal poll; at most 2 confirm lookups and 2 closes
  per poll cycle; exchange calls go through the usual rate limiter.

```yaml
exits:
  honor_site_close: true     # mirror site closes on the exchange (default on)
  close_confirm_polls: 2     # separate polls that must report the close (1-5)
  close_dry_run: false       # true = audit + notify only, send no orders
```

### Exchange key hygiene

- **Trade-only** keys — **no withdrawal** permission
- Enable **IP whitelist** when the venue supports it
- Paper first; then testnet; live last
- Supported venues: `binance`, `bybit`, `okx`, `bitget`, `kucoin`, `gate`,
  `lbank`, `toobit`, `mexc`, `xt`, `weex` (ccxt), and `bitunix` (native spot REST)
- Prefer **spot** first; `usdt_swap` is refused when `reduce_only` is unverified
- Venues without a distinct sandbox URL refuse `mode: testnet` (including WEEX,
  whose ccxt test URLs equal production)
- Live requires `--i-understand-the-risks` and
  `exchange.i_confirm_no_withdrawal_permission: true`

## Phases

| Phase | Status |
| --- | --- |
| 0 Scaffold + safety | done |
| 1 MyTraderBot signal client | done |
| 2 Exchange / paper / testnet / live | done (this branch) |
| 3 Risk & sizing | done |
| 4 Execution lifecycle & recovery | done |
| 5 CLI wizard, Telegram, Docker UX | GUI dashboard + one-click run + Docker/systemd |
| 6 Replay tests, CI, docs hardening | in progress |

## Optional: HTTPS with nginx (manual)

For a VPS with a public IP, you can put the dashboard behind **nginx** with HTTPS
without changing `install_server.sh`. This is optional and intended for beginners
who want a normal browser URL.

After the normal server install, from the app directory on the server:

```bash
sudo bash scripts/setup-nginx-ssl.sh
```

- **Domain + Let's Encrypt:** pass `--domain your.name` and `--email you@example.com`.
  The domain must have a DNS **A record** pointing to this server's public IP (the
  script checks that before requesting a certificate).
- **Self-signed (no domain):** omit `--domain` or use `--self-signed`. The script
  uses your server's public IP; browsers will show a security warning you can accept
  for testing.
- **Renewal:** Let's Encrypt certificates renew automatically via `certbot.timer`.
- **Revert:** `sudo bash scripts/setup-nginx-ssl.sh --uninstall` removes the nginx
  site and proxy settings; certificates are left on disk. Afterwards the dashboard
  listens on `127.0.0.1` only, so reach it with an SSH tunnel
  (`ssh -L 8765:127.0.0.1:8765 root@SERVER`, then open http://127.0.0.1:8765/).

Non-interactive example: `sudo bash scripts/setup-nginx-ssl.sh --domain dash.example.com --email you@example.com --yes`

## License

[MIT](LICENSE) — see also [DISCLAIMER.md](DISCLAIMER.md).

## SignalPilot Atlas RC1 Documentation
- Installation & Beginner Guide: INSTALLATION.md
- Architecture & API: ARCHITECTURE.md, docs/API.md
- Troubleshooting & Security: TROUBLESHOOTING.md, SECURITY.md, docs/SECURITY_AUDIT_REPORT.md
- Quality, Performance & Stability: docs/DESIGN_SYSTEM.md, docs/LOCALE_AUDIT_REPORT.md, docs/UI_UX_QA_REPORT.md, docs/PERFORMANCE_REPORT.md, docs/STABILITY_REPORT.md
- Deployment & Rollback (77.223.214.166): docs/DEPLOYMENT_PLAN.md, docs/ROLLBACK_PLAN.md
