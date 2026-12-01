"""HTTP routes for the local dashboard."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from signalpilot.exchange.capabilities import SUPPORTED_VENUES, get_capabilities
from signalpilot.gui.auth import (
    LIVE_CONFIRM_PHRASE,
    clear_authenticated,
    is_authenticated,
    issue_csrf,
    mark_authenticated,
    password_is_set,
    set_password,
    validate_csrf,
    verify_password,
)
from signalpilot.gui.botctl import BotController
from signalpilot.gui.configio import (
    apply_filters_form,
    apply_risk_form,
    list_to_csv,
    load_app_config,
    merge_mode_into_config,
    merge_setup_into_config,
    parse_csv_list,
    save_app_config,
    save_secrets_from_form,
    secret_masks,
)
from signalpilot.gui.connection import probe_connections
from signalpilot.gui.i18n import (
    DEFAULT_LANG,
    LANG_COOKIE,
    THEME_COOKIE,
    dir_for,
    is_supported,
    locale_choices,
    normalize_lang,
    resolve_lang,
    t,
)
from signalpilot.risk.limits import KillReason, RiskGuard
from signalpilot.storage import db as storage

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

router = APIRouter()

_ERROR_KEYS = {
    "csrf": "csrf_fail",
    "auth": "auth_required",
    "wrong": "wrong_password",
    "live": "error_live",
    "testnet": "error_testnet",
    "swap": "error_swap",
    "withdraw": "error_withdraw",
    "exchange": "error_exchange",
    "market": "error_market",
    "mode": "error_mode",
    "password": "error_password_short",
}

_FLASH_KEYS = {
    "saved": "saved",
    "started": "started",
    "stopped": "stopped",
    "killed": "killed",
}


def _lang(request: Request) -> str:
    return resolve_lang(
        cookie=request.cookies.get(LANG_COOKIE),
        accept_language=request.headers.get("accept-language"),
        default=str(getattr(request.app.state, "default_lang", DEFAULT_LANG)),
    )


def _theme(request: Request) -> str:
    raw = (request.cookies.get(THEME_COOKIE) or "dark").lower()
    return "light" if raw == "light" else "dark"


def _ctx(request: Request, **extra: Any) -> dict[str, Any]:
    lang = _lang(request)
    auth_required = bool(request.app.state.auth_required)
    flash_raw = request.query_params.get("flash")
    error_raw = request.query_params.get("error")
    cfg = extra.get("cfg")
    if cfg is None:
        try:
            config_path: Path = request.app.state.config_path
            cfg = load_app_config(config_path if config_path.is_file() else None)
        except Exception:  # noqa: BLE001
            cfg = None
    return {
        "request": request,
        "lang": lang,
        "dir": dir_for(lang),
        "theme": _theme(request),
        "t": lambda key: t(key, lang),
        "locales": locale_choices(),
        "csrf": issue_csrf(request),
        "auth_required": auth_required,
        "authenticated": is_authenticated(request, auth_required=auth_required),
        "flash": flash_raw,
        "flash_text": t(_FLASH_KEYS[flash_raw], lang) if flash_raw in _FLASH_KEYS else None,
        "error": error_raw,
        "error_text": t(_ERROR_KEYS[error_raw], lang) if error_raw in _ERROR_KEYS else None,
        "cfg": cfg,
        **extra,
    }


def _need_auth(request: Request) -> RedirectResponse | None:
    if is_authenticated(request, auth_required=bool(request.app.state.auth_required)):
        return None
    return RedirectResponse("/login?error=auth", status_code=303)


def _check_csrf(request: Request, token: str | None) -> RedirectResponse | None:
    if validate_csrf(request, token):
        return None
    return RedirectResponse(f"{request.url.path}?error=csrf", status_code=303)


def _paths(request: Request) -> tuple[Path, Path, Path]:
    root: Path = request.app.state.root
    config_path: Path = request.app.state.config_path
    data_dir: Path = request.app.state.data_dir
    return root, config_path, data_dir


def _status_payload(request: Request) -> dict[str, Any]:
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    bot = BotController(data_dir).status()
    positions: list[dict[str, Any]] = []
    orders: list[dict[str, Any]] = []
    signals: list[dict[str, Any]] = []
    pnl = 0.0
    equity_hw: float | None = None
    killed = False
    kill_reason: str | None = None
    assert cfg.db_path is not None
    conn = storage.connect(cfg.db_path)
    try:
        storage.init_schema(conn)
        positions = storage.list_open_positions(conn)
        orders = storage.list_open_orders(conn)
        signals = storage.fetch_all_processed(conn)[:50]
        risk = storage.load_risk_state(conn)
        pnl = risk.session_realized_pnl
        equity_hw = risk.equity_high_water
        killed = risk.killed
        kill_reason = risk.reason
    finally:
        conn.close()
    return {
        "cfg": cfg,
        "bot": bot,
        "positions": positions,
        "orders": orders,
        "signals": signals,
        "pnl": pnl,
        "equity_hw": equity_hw,
        "killed": killed,
        "kill_reason": kill_reason,
    }


@router.get("/healthz")
def healthz() -> dict[str, str]:
    """Liveness probe — no auth, no secrets."""
    return {"status": "ok"}


def _safe_return_path(request: Request) -> str:
    referer = request.headers.get("referer") or "/"
    if referer.startswith("/"):
        return referer
    if referer.startswith("http://") or referer.startswith("https://"):
        from urllib.parse import urlparse

        parsed = urlparse(referer)
        dest = parsed.path or "/"
        if parsed.query:
            dest = f"{dest}?{parsed.query}"
        return dest
    return "/"


@router.get("/lang/{code}")
def set_lang(request: Request, code: str) -> RedirectResponse:
    primary = code.split("-", 1)[0].lower()
    if is_supported(primary) or primary.startswith("zh"):
        lang = normalize_lang(code)
    else:
        lang = DEFAULT_LANG
    resp = RedirectResponse(_safe_return_path(request), status_code=303)
    resp.set_cookie(
        LANG_COOKIE,
        lang,
        max_age=180 * 24 * 60 * 60,
        httponly=False,
        samesite="lax",
    )
    return resp


@router.get("/theme/{name}")
def set_theme(request: Request, name: str) -> RedirectResponse:
    theme = "light" if name.lower() == "light" else "dark"
    resp = RedirectResponse(_safe_return_path(request), status_code=303)
    resp.set_cookie(
        THEME_COOKIE,
        theme,
        max_age=180 * 24 * 60 * 60,
        httponly=False,
        samesite="lax",
    )
    return resp


@router.get("/login", response_class=HTMLResponse, response_model=None)
def login_page(request: Request) -> HTMLResponse:
    data_dir = request.app.state.data_dir
    return templates.TemplateResponse(
        request,
        "login.html",
        _ctx(request, password_set=password_is_set(data_dir)),
    )


@router.post("/login")
def login_submit(
    request: Request,
    csrf_token: str = Form(...),
    password: str = Form(""),
    new_password: str = Form(""),
) -> RedirectResponse:
    bad = _check_csrf(request, csrf_token)
    if bad:
        return bad
    data_dir: Path = request.app.state.data_dir
    if not password_is_set(data_dir):
        try:
            set_password(data_dir, new_password or password)
        except ValueError:
            return RedirectResponse("/login?error=password", status_code=303)
        mark_authenticated(request)
        return RedirectResponse("/?flash=saved", status_code=303)
    if verify_password(data_dir, password):
        mark_authenticated(request)
        return RedirectResponse("/", status_code=303)
    return RedirectResponse("/login?error=wrong", status_code=303)


@router.post("/logout")
def logout(request: Request, csrf_token: str = Form(...)) -> RedirectResponse:
    bad = _check_csrf(request, csrf_token)
    if bad:
        return bad
    clear_authenticated(request)
    return RedirectResponse("/login", status_code=303)


@router.get("/", response_class=HTMLResponse, response_model=None)
def status_page(request: Request) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    return templates.TemplateResponse(
        request,
        "status.html",
        _ctx(request, **_status_payload(request)),
    )


@router.get("/partials/status", response_class=HTMLResponse, response_model=None)
def status_partial(request: Request) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    return templates.TemplateResponse(
        request,
        "partials/status_body.html",
        _ctx(request, **_status_payload(request)),
    )


@router.get("/setup", response_class=HTMLResponse, response_model=None)
def setup_page(request: Request) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    _, config_path, _ = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    caps = get_capabilities(cfg.exchange.name)
    venue_notes = {v: get_capabilities(v).notes for v in SUPPORTED_VENUES}
    return templates.TemplateResponse(
        request,
        "setup.html",
        _ctx(
            request,
            cfg=cfg,
            venues=SUPPORTED_VENUES,
            caps=caps,
            venue_notes=venue_notes,
            masks=secret_masks(request.app.state.env_path),
        ),
    )


@router.post("/setup")
async def setup_save(
    request: Request,
    csrf_token: str = Form(...),
    exchange: str = Form(...),
    market_type: str = Form(...),
    mtb_key: str = Form(""),
    exchange_key: str = Form(""),
    exchange_secret: str = Form(""),
    passphrase: str = Form(""),
    uid: str = Form(""),
) -> RedirectResponse:
    denied = _need_auth(request)
    if denied:
        return denied
    bad = _check_csrf(request, csrf_token)
    if bad:
        return bad
    _, config_path, _ = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    if exchange not in SUPPORTED_VENUES:
        return RedirectResponse("/setup?error=exchange", status_code=303)
    if market_type not in ("spot", "usdt_swap"):
        return RedirectResponse("/setup?error=market", status_code=303)
    caps = get_capabilities(exchange)
    if market_type == "usdt_swap" and not caps.usdt_swap:
        return RedirectResponse("/setup?error=swap", status_code=303)
    cfg = merge_setup_into_config(cfg, exchange=exchange, market_type=market_type)
    save_app_config(cfg, config_path)
    save_secrets_from_form(
        mtb_key=mtb_key or None,
        exchange_key=exchange_key or None,
        exchange_secret=exchange_secret or None,
        passphrase=passphrase or None,
        uid=uid or None,
        env_path=request.app.state.env_path,
    )
    return RedirectResponse("/setup?flash=saved", status_code=303)


@router.get("/mode", response_class=HTMLResponse, response_model=None)
def mode_page(request: Request) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    _, config_path, _ = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    caps = get_capabilities(cfg.exchange.name)
    return templates.TemplateResponse(
        request,
        "mode.html",
        _ctx(request, cfg=cfg, caps=caps, live_phrase=LIVE_CONFIRM_PHRASE),
    )


@router.post("/mode")
def mode_save(
    request: Request,
    csrf_token: str = Form(...),
    mode: str = Form(...),
    no_withdrawal: str | None = Form(None),
    live_confirm: str = Form(""),
) -> RedirectResponse:
    denied = _need_auth(request)
    if denied:
        return denied
    bad = _check_csrf(request, csrf_token)
    if bad:
        return bad
    if mode not in ("paper", "testnet", "live"):
        return RedirectResponse("/mode?error=mode", status_code=303)
    _, config_path, _ = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    caps = get_capabilities(cfg.exchange.name)
    if mode == "testnet" and not caps.sandbox_supported:
        return RedirectResponse("/mode?error=testnet", status_code=303)
    if mode == "live":
        if live_confirm.strip() != LIVE_CONFIRM_PHRASE:
            return RedirectResponse("/mode?error=live", status_code=303)
        if not no_withdrawal:
            return RedirectResponse("/mode?error=withdraw", status_code=303)
    no_wd = bool(no_withdrawal) if mode in ("testnet", "live") else False
    cfg = merge_mode_into_config(cfg, mode=mode, no_withdrawal=no_wd)
    save_app_config(cfg, config_path)
    return RedirectResponse("/mode?flash=saved", status_code=303)


@router.get("/risk", response_class=HTMLResponse, response_model=None)
def risk_page(request: Request) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    _, config_path, _ = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    return templates.TemplateResponse(request, "risk.html", _ctx(request, cfg=cfg))


@router.post("/risk")
def risk_save(
    request: Request,
    csrf_token: str = Form(...),
    max_concurrent_positions: int = Form(...),
    daily_loss_limit_pct: float = Form(...),
    max_drawdown_pct: float = Form(...),
    leverage: int = Form(...),
    flatten_on_kill: str | None = Form(None),
) -> RedirectResponse:
    denied = _need_auth(request)
    if denied:
        return denied
    bad = _check_csrf(request, csrf_token)
    if bad:
        return bad
    _, config_path, _ = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    cfg = apply_risk_form(
        cfg,
        max_concurrent_positions=max(1, max_concurrent_positions),
        daily_loss_limit_pct=max(0.0, daily_loss_limit_pct),
        max_drawdown_pct=max(0.0, max_drawdown_pct),
        leverage=max(1, leverage),
        flatten_on_kill=bool(flatten_on_kill),
    )
    save_app_config(cfg, config_path)
    return RedirectResponse("/risk?flash=saved", status_code=303)


@router.get("/filters", response_class=HTMLResponse, response_model=None)
def filters_page(request: Request) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    _, config_path, _ = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    return templates.TemplateResponse(
        request,
        "filters.html",
        _ctx(
            request,
            cfg=cfg,
            strategy_ids=list_to_csv(cfg.signals.strategy_ids),
            symbol_allow=list_to_csv(cfg.signals.symbol_allow),
            symbol_deny=list_to_csv(cfg.signals.symbol_deny),
            sides=set(cfg.signals.side_allow),
        ),
    )


@router.post("/filters")
def filters_save(
    request: Request,
    csrf_token: str = Form(...),
    strategy_ids: str = Form(""),
    symbol_allow: str = Form(""),
    symbol_deny: str = Form(""),
    side_long: str | None = Form(None),
    side_short: str | None = Form(None),
) -> RedirectResponse:
    denied = _need_auth(request)
    if denied:
        return denied
    bad = _check_csrf(request, csrf_token)
    if bad:
        return bad
    sides: list[str] = []
    if side_long:
        sides.append("long")
    if side_short:
        sides.append("short")
    _, config_path, _ = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    cfg = apply_filters_form(
        cfg,
        strategy_ids=parse_csv_list(strategy_ids),
        symbol_allow=parse_csv_list(symbol_allow),
        symbol_deny=parse_csv_list(symbol_deny),
        side_allow=sides,
    )
    save_app_config(cfg, config_path)
    return RedirectResponse("/filters?flash=saved", status_code=303)


@router.post("/control/start")
def control_start(request: Request, csrf_token: str = Form(...)) -> RedirectResponse:
    denied = _need_auth(request)
    if denied:
        return denied
    bad = _check_csrf(request, csrf_token)
    if bad:
        return bad
    root, config_path, data_dir = _paths(request)
    if not config_path.is_file():
        save_app_config(load_app_config(None), config_path)
    cfg = load_app_config(config_path)
    BotController(data_dir).start(config_path, mode=cfg.mode, cwd=root)
    return RedirectResponse("/?flash=started", status_code=303)


@router.post("/control/stop")
def control_stop(request: Request, csrf_token: str = Form(...)) -> RedirectResponse:
    denied = _need_auth(request)
    if denied:
        return denied
    bad = _check_csrf(request, csrf_token)
    if bad:
        return bad
    _, _, data_dir = _paths(request)
    BotController(data_dir).stop()
    return RedirectResponse("/?flash=stopped", status_code=303)


@router.post("/control/kill")
def control_kill(request: Request, csrf_token: str = Form(...)) -> RedirectResponse:
    denied = _need_auth(request)
    if denied:
        return denied
    bad = _check_csrf(request, csrf_token)
    if bad:
        return bad
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    assert cfg.db_path is not None
    conn = storage.connect(cfg.db_path)
    try:
        storage.init_schema(conn)
        RiskGuard(conn, cfg.risk).kill(KillReason.manual)
    finally:
        conn.close()
    BotController(data_dir).stop()
    return RedirectResponse("/?flash=killed", status_code=303)


@router.post("/test-connection")
def test_connection_route(
    request: Request, csrf_token: str = Form(...)
) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    bad = _check_csrf(request, csrf_token)
    if bad:
        return bad
    from signalpilot.envfile import load_env_file

    load_env_file(request.app.state.env_path)
    _, config_path, _ = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    probe = probe_connections(cfg)
    return templates.TemplateResponse(
        request,
        "partials/probe.html",
        _ctx(request, probe=probe, cfg=cfg),
    )


@router.get("/logs", response_class=HTMLResponse, response_model=None)
def logs_page(request: Request) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    _, _, data_dir = _paths(request)
    log_text = BotController(data_dir).read_log_tail()
    lang = _lang(request)
    return templates.TemplateResponse(
        request,
        "logs.html",
        _ctx(request, log_text=log_text or t("logs_empty", lang)),
    )


@router.get("/system/health", response_class=HTMLResponse, response_model=None)
def system_health(request: Request) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    _, _, data_dir = _paths(request)
    ctl = BotController(data_dir)
    lang = _lang(request)
    body = f"<pre>process={ctl.state()}\nvenue=configured</pre>"
    return HTMLResponse(
        f"<html><head><title>Health</title></head><body>{body}</body></html>"
    )


@router.get("/system/emergency", response_class=HTMLResponse, response_model=None)
def system_emergency(request: Request) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    conn = storage.connect(cfg.db_path or data_dir / "signalpilot.db")
    emerg = storage.load_emergency(conn)
    conn.close()
    return HTMLResponse(f"<pre>level={emerg.level} reason={emerg.reason or ''}</pre>")


@router.get("/system/regime", response_class=HTMLResponse, response_model=None)
def system_regime(request: Request) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    conn = storage.connect(cfg.db_path or data_dir / "signalpilot.db")
    regime = storage.load_market_regime(conn)
    conn.close()
    return HTMLResponse(f"<pre>state={regime.state} expires={regime.expires_at or ''}</pre>")


@router.get("/system/positions", response_class=HTMLResponse, response_model=None)
def system_positions(request: Request) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    conn = storage.connect(cfg.db_path or data_dir / "signalpilot.db")
    rows = storage.list_open_positions(conn)
    conn.close()
    lines = "\n".join(f"{r['signal_id']} {r['symbol']} qty={r['qty']} stop={r['has_stop']}" for r in rows)
    return HTMLResponse(f"<pre>{lines or 'none'}</pre>")


@router.get("/system/performance", response_class=HTMLResponse, response_model=None)
def system_performance(request: Request) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    from signalpilot.risk.portfolio_registry import PortfolioRiskRegistry

    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    conn = storage.connect(cfg.db_path or data_dir / "signalpilot.db")
    reg = PortfolioRiskRegistry()
    reg.refresh(conn, venue=cfg.exchange.name)
    risk = storage.load_risk_state(conn)
    conn.close()
    body = f"venue={cfg.exchange.name} notional={reg.total_notional_usdt():.2f} session_pnl={risk.session_realized_pnl}"
    return HTMLResponse(f"<pre>{body}</pre>")


@router.get("/system/orders", response_class=HTMLResponse, response_model=None)
def system_orders(request: Request) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    conn = storage.connect(cfg.db_path or data_dir / "signalpilot.db")
    rows = storage.list_open_orders(conn)
    conn.close()
    lines = "\n".join(
        f"{r['client_order_id']} {r.get('leg')} {r.get('status')} sig={r.get('signal_id')}"
        for r in rows
    )
    return HTMLResponse(f"<pre>{lines or 'none'}</pre>")


@router.get("/system/signals", response_class=HTMLResponse, response_model=None)
def system_signals_inbox(request: Request) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    conn = storage.connect(cfg.db_path or data_dir / "signalpilot.db")
    cur = conn.execute(
        "SELECT signal_id, status, received_at FROM signal_queue ORDER BY id DESC LIMIT 50"
    )
    rows = cur.fetchall()
    conn.close()
    lines = "\n".join(f"{r['signal_id']} {r['status']} {r['received_at']}" for r in rows)
    return HTMLResponse(f"<pre>{lines or 'empty queue'}</pre>")


@router.get("/system/queue", response_class=HTMLResponse, response_model=None)
def system_queue(request: Request) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    conn = storage.connect(cfg.db_path or data_dir / "signalpilot.db")
    cur = conn.execute(
        "SELECT status, COUNT(*) AS n FROM signal_queue GROUP BY status ORDER BY status"
    )
    rows = cur.fetchall()
    dlq = conn.execute("SELECT COUNT(*) FROM signal_dlq").fetchone()[0]
    conn.close()
    lines = "\n".join(f"{r['status']}={r['n']}" for r in rows)
    return HTMLResponse(f"<pre>queue:\n{lines or 'empty'}\nDLQ={dlq}</pre>")


@router.get("/system/guardian", response_class=HTMLResponse, response_model=None)
def system_guardian(request: Request) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    from signalpilot.execution.guardian import audit_protection

    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    conn = storage.connect(cfg.db_path or data_dir / "signalpilot.db")
    report = audit_protection(conn)
    conn.close()
    body = (
        f"unprotected={report.unprotected} qty_mismatch={report.qty_mismatch} "
        f"repaired={report.repaired}"
    )
    return HTMLResponse(f"<pre>{body}</pre>")


@router.get("/system/unknown", response_class=HTMLResponse, response_model=None)
def system_unknown(request: Request) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    from signalpilot.execution.unknown_guard import count_unresolved_unknown

    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    conn = storage.connect(cfg.db_path or data_dir / "signalpilot.db")
    n = count_unresolved_unknown(conn)
    rows = storage.list_orders_with_status(conn, "unknown") + storage.list_orders_with_status(
        conn, "UNKNOWN"
    )
    conn.close()
    lines = "\n".join(f"{r['client_order_id']} {r.get('leg')} sig={r.get('signal_id')}" for r in rows)
    return HTMLResponse(f"<pre>unresolved={n}\n{lines or 'none'}</pre>")


@router.get("/system/transitions", response_class=HTMLResponse, response_model=None)
def system_transitions(request: Request) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    conn = storage.connect(cfg.db_path or data_dir / "signalpilot.db")
    cur = conn.execute(
        "SELECT entity_type, entity_id, from_state, to_state, detail, created_at "
        "FROM state_transitions ORDER BY id DESC LIMIT 40"
    )
    rows = cur.fetchall()
    conn.close()
    lines = "\n".join(
        f"{r['created_at']} {r['entity_type']}/{r['entity_id']} "
        f"{r['from_state']}->{r['to_state']} {r['detail'] or ''}"
        for r in rows
    )
    return HTMLResponse(f"<pre>{lines or 'empty'}</pre>")


@router.get("/system/audit", response_class=HTMLResponse, response_model=None)
def system_audit(request: Request) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    conn = storage.connect(cfg.db_path or data_dir / "signalpilot.db")
    cur = conn.execute(
        "SELECT action, detail, created_at FROM risk_audit ORDER BY id DESC LIMIT 50"
    )
    rows = cur.fetchall()
    conn.close()
    lines = "\n".join(f"{r['created_at']} {r['action']} {r['detail'] or ''}" for r in rows)
    return HTMLResponse(f"<pre>{lines or 'empty'}</pre>")


__all__ = ["TEMPLATES_DIR", "router"]
