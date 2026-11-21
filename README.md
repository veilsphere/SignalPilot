# SignalPilot

**Execution-only** open-source Python bot: receive trading signals from
[MyTraderBot](https://mytraderbot.online/en/docs/api) and open/manage positions on
the exchange **you** choose with **your** API keys.

MyTraderBot’s public API does **not** place orders. SignalPilot places orders
only when you enable `testnet` or `live` (default is **paper**).

> Not financial advice. You can lose money. See [DISCLAIMER.md](DISCLAIMER.md).

## شروع سریع (بدون برنامه‌نویسی)

داشبورد وب محلی — پیش‌فرض **کاغذی (paper)**، بدون سفارش واقعی تا خودتان حالت را عوض کنید.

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

از لپ‌تاپ با تونل SSH:

```bash
ssh -L 8765:127.0.0.1:8765 USER@SERVER
# سپس http://127.0.0.1:8765/
```

اگر GUI روی `0.0.0.0` باشد، در اولین ورود باید رمز داشبورد بگذارید؛ ترجیحاً فقط تونل SSH.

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
  gui/                # local FastAPI + HTML/HTMX dashboard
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

Prefer `./run.sh` / `run.bat` above. From a checkout:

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

Each signal carries `account_risk_pct` (percent of the account to lose if the stop
hits). The payload's own `risk_pct` is the **stop distance** and is never used for sizing.

```
effective_stop = |entry - initial_stop| / entry + 2*fee (0.1%/side) + slippage (0.05%)
notional       = equity * account_risk_pct/100 / effective_stop
qty            = notional / entry          (rounded DOWN to the exchange step)
margin         = notional / leverage       (leverage never changes risk)
```

Risk % resolution: `SIGNALPILOT_RISK_OVERRIDES` (by strategy_id) > signal `account_risk_pct`
> `SIGNALPILOT_DEFAULT_RISK_PCT`, then clamped to `[MIN, MAX]`. All variables are listed in
[.env.example](.env.example); malformed values stop startup instead of being ignored.

`.env` is loaded automatically at startup (`./.env`, or the path in `SIGNALPILOT_ENV_FILE`; set it
empty to disable). Only `SIGNALPILOT_*` keys are read and variables already set in the real
environment are never overridden. Startup logs the active overrides (`strategy_id:pct` only).

Safety: a new entry is skipped (with a logged reason) when it would push summed open risk
above `SIGNALPILOT_MAX_TOTAL_OPEN_RISK_PCT`, when the rounded size is below the exchange
minimum amount/cost, when the stop is missing or on the wrong side, or when margin would
exceed equity. Size is computed once at entry; partial closes are fractions of that size
(open risk shrinks with the size left). Moving the stop to breakeven sets that trade's open
risk to 0. Paper, testnet and live run the same sizing code; paper stays the default.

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

## License

[MIT](LICENSE) — see also [DISCLAIMER.md](DISCLAIMER.md).
