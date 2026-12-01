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
from signalpilot.gui.operator_context import db_conn_for_cfg, operator_glance
from signalpilot.gui.overview_data import (
    balance_summary,
    beginner_stats,
    connection_summaries,
    probe_cached,
    venue_setup_tip_key,
)
from signalpilot.emergency.engine import EmergencyEngine, EmergencyLevel
from signalpilot.exchange.factory import create_adapter
from signalpilot.secrets import Secrets
from signalpilot.envfile import load_env_file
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
    "emergency_confirm": "emergency_confirm_rejected",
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
    raw = (request.cookies.get(THEME_COOKIE) or "light").lower()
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
        glance = operator_glance(conn, cfg=cfg, bot=bot, killed=killed)
        stats = beginner_stats(conn, session_pnl=pnl)
    finally:
        conn.close()
    try:
        probe = probe_cached(request, cfg, request.app.state.env_path)
    except Exception:  # noqa: BLE001
        probe = None
    balance = balance_summary(cfg, probe)
    connections = connection_summaries(probe)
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
        "glance": glance,
        "stats": stats,
        "balance": balance,
        "connections": connections,
    }


def _system_template(request: Request, name: str, **extra: Any) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    return templates.TemplateResponse(
        request,
        name,
        _ctx(request, **_status_payload(request), **extra),
    )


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
    lang = _lang(request)
    setup_tip_key = venue_setup_tip_key(cfg)
    from signalpilot.gui.overview_data import setup_tip_key as tip_key_for

    venue_tip_texts: dict[str, str] = {}
    for v in SUPPORTED_VENUES:
        key = tip_key_for(v, cfg.exchange.market_type)
        venue_tip_texts[v] = t(key, lang) if key else ""
    venue_tip_text = t(setup_tip_key, lang) if setup_tip_key else ""
    return templates.TemplateResponse(
        request,
        "setup.html",
        _ctx(
            request,
            cfg=cfg,
            venues=SUPPORTED_VENUES,
            caps=caps,
            venue_tip_text=venue_tip_text,
            venue_tip_texts=venue_tip_texts,
            kucoin_spot_tip=t("tip_kucoin_spot", lang),
            kucoin_swap_tip=t("tip_kucoin_swap", lang),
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
    log_text = BotController(data_dir).read_log_tail() or ""
    return templates.TemplateResponse(
        request,
        "logs.html",
        _ctx(request, log_text=log_text, log_has_content=bool(log_text.strip())),
    )


@router.post("/control/pause-l1")
def control_pause_l1(request: Request, csrf_token: str = Form(...)) -> RedirectResponse:
    denied = _need_auth(request)
    if denied:
        return denied
    bad = _check_csrf(request, csrf_token)
    if bad:
        return bad
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    conn = db_conn_for_cfg(cfg, data_dir)
    try:
        EmergencyEngine(conn).trigger(
            EmergencyLevel.level_1,
            reason="operator_pause_l1",
            detail="dashboard",
            trigger_key="gui:l1",
        )
    finally:
        conn.close()
    return RedirectResponse("/system/emergency?flash=saved", status_code=303)


def _emergency_phrase_ok(request: Request, phrase: str, key: str) -> bool:
    lang = _lang(request)
    return phrase.strip() == t(key, lang)


@router.post("/control/emergency/l2")
def control_emergency_l2(
    request: Request,
    csrf_token: str = Form(...),
    confirm_phrase: str = Form(""),
) -> RedirectResponse:
    denied = _need_auth(request)
    if denied:
        return denied
    bad = _check_csrf(request, csrf_token)
    if bad:
        return bad
    if not _emergency_phrase_ok(request, confirm_phrase, "emergency_confirm_l2_phrase"):
        return RedirectResponse("/system/emergency?error=emergency_confirm", status_code=303)
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    load_env_file(request.app.state.env_path)
    conn = db_conn_for_cfg(cfg, data_dir)
    try:
        adapter = create_adapter(cfg, Secrets())
        adapter.connect()
        EmergencyEngine(conn).trigger_and_apply(
            EmergencyLevel.level_2,
            adapter,
            reason="dashboard_l2",
            detail="operator",
            trigger_key="gui:l2",
            market_type=cfg.exchange.market_type,
        )
    finally:
        conn.close()
    return RedirectResponse("/system/emergency?flash=saved", status_code=303)


@router.post("/control/emergency/l3")
def control_emergency_l3(
    request: Request,
    csrf_token: str = Form(...),
    confirm_phrase: str = Form(""),
) -> RedirectResponse:
    denied = _need_auth(request)
    if denied:
        return denied
    bad = _check_csrf(request, csrf_token)
    if bad:
        return bad
    if not _emergency_phrase_ok(request, confirm_phrase, "emergency_confirm_l3_phrase"):
        return RedirectResponse("/system/emergency?error=emergency_confirm", status_code=303)
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    load_env_file(request.app.state.env_path)
    conn = db_conn_for_cfg(cfg, data_dir)
    try:
        adapter = create_adapter(cfg, Secrets())
        adapter.connect()
        EmergencyEngine(conn).trigger_and_apply(
            EmergencyLevel.level_3,
            adapter,
            reason="dashboard_l3",
            detail="operator",
            trigger_key="gui:l3",
            l3_reduce_pct=cfg.emergency.l3_reduce_pct,
            market_type=cfg.exchange.market_type,
        )
    finally:
        conn.close()
    return RedirectResponse("/system/emergency?flash=saved", status_code=303)


@router.get("/system/health", response_class=HTMLResponse, response_model=None)
def system_health(request: Request) -> Any:
    return _system_template(request, "system/health.html")


@router.get("/system/emergency", response_class=HTMLResponse, response_model=None)
def system_emergency(request: Request) -> Any:
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    conn = db_conn_for_cfg(cfg, data_dir)
    try:
        emerg = storage.load_emergency(conn)
    finally:
        conn.close()
    return _system_template(request, "system/emergency.html", emerg=emerg)


@router.get("/system/regime", response_class=HTMLResponse, response_model=None)
def system_regime(request: Request) -> Any:
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    conn = db_conn_for_cfg(cfg, data_dir)
    try:
        regime = storage.load_market_regime(conn)
    finally:
        conn.close()
    return _system_template(request, "system/regime.html", regime=regime)


@router.get("/system/positions", response_class=HTMLResponse, response_model=None)
def system_positions(request: Request) -> Any:
    return _system_template(request, "system/positions.html")


@router.get("/system/performance", response_class=HTMLResponse, response_model=None)
def system_performance(request: Request) -> Any:
    from signalpilot.risk.portfolio_registry import PortfolioRiskRegistry

    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    conn = db_conn_for_cfg(cfg, data_dir)
    notional = 0.0
    session_pnl = 0.0
    try:
        reg = PortfolioRiskRegistry()
        reg.refresh(conn, venue=cfg.exchange.name)
        notional = reg.total_notional_usdt()
        risk = storage.load_risk_state(conn)
        session_pnl = risk.session_realized_pnl
    finally:
        conn.close()
    return _system_template(
        request,
        "system/performance.html",
        notional=notional,
        session_pnl=session_pnl,
    )


@router.get("/system/orders", response_class=HTMLResponse, response_model=None)
def system_orders(request: Request) -> Any:
    payload = _status_payload(request)
    return _system_template(request, "system/orders.html", rows=payload["orders"])


@router.get("/system/signals", response_class=HTMLResponse, response_model=None)
def system_signals_inbox(request: Request) -> Any:
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    conn = db_conn_for_cfg(cfg, data_dir)
    try:
        cur = conn.execute(
            "SELECT signal_id AS id, status, received_at FROM signal_queue "
            "ORDER BY id DESC LIMIT 50"
        )
        rows = [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()
    return _system_template(request, "system/signals.html", rows=rows)


@router.get("/system/queue", response_class=HTMLResponse, response_model=None)
def system_queue(request: Request) -> Any:
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    conn = db_conn_for_cfg(cfg, data_dir)
    try:
        cur = conn.execute(
            "SELECT status, COUNT(*) AS n FROM signal_queue GROUP BY status ORDER BY status"
        )
        counts = [dict(r) for r in cur.fetchall()]
        dlq = int(conn.execute("SELECT COUNT(*) FROM signal_dlq").fetchone()[0])
    finally:
        conn.close()
    return _system_template(request, "system/queue.html", counts=counts, dlq=dlq)


@router.get("/system/guardian", response_class=HTMLResponse, response_model=None)
def system_guardian(request: Request) -> Any:
    from signalpilot.execution.guardian import audit_protection

    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    conn = db_conn_for_cfg(cfg, data_dir)
    try:
        report = audit_protection(conn)
    finally:
        conn.close()
    return _system_template(request, "system/guardian.html", report=report)


@router.get("/system/unknown", response_class=HTMLResponse, response_model=None)
def system_unknown(request: Request) -> Any:
    from signalpilot.execution.unknown_guard import count_unresolved_unknown

    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    conn = db_conn_for_cfg(cfg, data_dir)
    try:
        unresolved = count_unresolved_unknown(conn)
        rows = storage.list_orders_with_status(conn, "unknown") + storage.list_orders_with_status(
            conn, "UNKNOWN"
        )
    finally:
        conn.close()
    return _system_template(request, "system/unknown.html", unresolved=unresolved, rows=rows)


@router.get("/system/transitions", response_class=HTMLResponse, response_model=None)
def system_transitions(request: Request) -> Any:
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    conn = db_conn_for_cfg(cfg, data_dir)
    try:
        cur = conn.execute(
            "SELECT entity_type, entity_id, from_state, to_state, detail, created_at "
            "FROM state_transitions ORDER BY id DESC LIMIT 40"
        )
        rows = [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()
    return _system_template(request, "system/transitions.html", rows=rows)


@router.get("/system/audit", response_class=HTMLResponse, response_model=None)
def system_audit(request: Request) -> Any:
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    conn = db_conn_for_cfg(cfg, data_dir)
    try:
        cur = conn.execute(
            "SELECT action, detail, created_at FROM risk_audit ORDER BY id DESC LIMIT 50"
        )
        rows = [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()
    return _system_template(request, "system/audit.html", rows=rows)


__all__ = ["TEMPLATES_DIR", "router"]
