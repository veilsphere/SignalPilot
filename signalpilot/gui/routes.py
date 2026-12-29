"""HTTP routes for the local dashboard."""

from __future__ import annotations

import html
import logging
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from signalpilot import __version__
from signalpilot.analytics.exchange_pnl import venue_positions_by_display
from signalpilot.config import AppConfig, Mode
from signalpilot.emergency.engine import EmergencyEngine, EmergencyLevel
from signalpilot.envfile import load_env_file
from signalpilot.exchange.capabilities import SUPPORTED_VENUES, get_capabilities
from signalpilot.exchange.factory import create_adapter
from signalpilot.execution.operator_close import close_open_signal
from signalpilot.gui.account_feed import (
    build_signal_cards,
    build_signals_inbox_page,
    format_feed_timestamp,
    skip_reason_i18n_key,
)
from signalpilot.gui.auth import (
    GUI_USERNAME,
    LIVE_CONFIRM_PHRASE,
    clear_login_failures,
    clear_session,
    client_ip,
    is_authenticated,
    is_login_locked,
    issue_csrf,
    mark_authenticated,
    password_is_set,
    record_login_failure,
    set_password,
    validate_csrf,
    verify_password,
    verify_username,
)
from signalpilot.gui.botctl import BotController
from signalpilot.gui.configio import (
    apply_filters_form,
    apply_risk_form,
    is_simple_setup_complete,
    list_to_csv,
    load_app_config,
    mark_setup_complete,
    merge_mode_into_config,
    merge_setup_into_config,
    merge_telegram_notifications,
    parse_csv_list,
    risk_settings_are_risky,
    save_app_config,
    save_secrets_from_form,
    save_telegram_token_from_form,
    secret_masks,
    trading_keys_ready,
)
from signalpilot.gui.connection import probe_connections
from signalpilot.gui.history_view import (
    closed_positions_page,
    queue_signal_counts,
    transitions_page,
)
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
from signalpilot.gui.operator_context import db_conn_for_cfg, operator_glance
from signalpilot.gui.orders_view import build_orders_page
from signalpilot.gui.overview_data import (
    balance_summary,
    beginner_stats,
    connection_summaries,
    pro_quickstart_steps,
    probe_cached,
    setup_checklist_steps,
    simple_result_tiles,
    venue_setup_tip_key,
    watch_symbols,
)
from signalpilot.gui.performance_view import build_performance_view
from signalpilot.gui.presets import apply_preset, list_preset_ids
from signalpilot.gui.public_tickers import fetch_header_tickers, format_change, format_last
from signalpilot.gui.regime_view import build_regime_view
from signalpilot.gui.static_assets import asset_url
from signalpilot.gui.symbol_icons import icon_url as symbol_icon_url
from signalpilot.gui.telegram_view import (
    build_telegram_page_state,
    validate_chat_id,
    validate_digest_hour,
    validate_poll_seconds,
    validate_telegram_token,
)
from signalpilot.gui.ui_format import fmt_num, fmt_signed
from signalpilot.gui.updates import UPDATE_APPLY_PHRASE, apply_fast_forward, check_for_updates
from signalpilot.operator_audit import (
    CATEGORIES,
    PAGE_SIZE,
    append_operator_audit,
    list_operator_audit,
)
from signalpilot.risk.limits import KillReason, RiskGuard
from signalpilot.secrets import (
    Secrets,
    SecretsError,
    load_secrets,
)
from signalpilot.storage import db as storage

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.globals["asset_url"] = asset_url
templates.env.filters["format_feed_timestamp"] = format_feed_timestamp
templates.env.filters["ticker_last"] = format_last
templates.env.filters["ticker_chg"] = format_change
templates.env.filters["num"] = fmt_num
templates.env.filters["signed"] = fmt_signed

router = APIRouter()

VIEW_COOKIE = "ui_view"
VIEW_COOKIE_MAX_AGE = 180 * 24 * 60 * 60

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
    "lockout": "login_lockout",
    "confirm": "error_password_confirm",
    "emergency_confirm": "emergency_confirm_rejected",
    "preset": "error_preset_missing",
    "keys_live": "error_keys_live",
    "updates_confirm": "updates_error_confirm",
    "config_write": "error_config_write",
    "telegram_token": "telegram_error_token",
    "telegram_chat": "telegram_error_chat_id",
    "telegram_test": "telegram_error_test",
    "telegram_settings": "telegram_error_settings",
    "start_failed": "error_start_failed",
    "stop_failed": "error_stop_failed",
    "close_failed": "error_close_failed",
    "stop_all_failed": "error_stop_all_failed",
    "close_missing": "error_close_missing",
    "close_no_signal": "error_close_no_signal",
    "unknown_missing": "error_unknown_missing",
    "unknown_review_failed": "error_unknown_review_failed",
    "risk_confirm": "error_risk_confirm",
    "risk_invalid": "error_risk_invalid",
}

_FLASH_KEYS = {
    "saved": "saved",
    "started": "started",
    "started_keys_warn": "flash_started_keys_warn",
    "stopped": "stopped",
    "killed": "killed",
    "stop_all": "flash_stop_all",
    "stop_all_partial": "flash_stop_all_partial",
    "telegram_saved": "telegram_flash_saved",
    "telegram_test": "telegram_flash_test_sent",
    "closed": "flash_position_closed",
    "unknown_reviewed": "flash_unknown_reviewed",
    "unknown_not_on_exchange": "flash_unknown_not_on_exchange",
    "risk_saved_reloaded": "flash_risk_saved_reloaded",
    "risk_saved_reload_failed": "flash_risk_saved_reload_failed",
    "risk_saved_worker_stopped": "flash_risk_saved_worker_stopped",
}

logger = logging.getLogger(__name__)


def _config_write_redirect(target: str) -> RedirectResponse:
    return RedirectResponse(f"{target}?error=config_write", status_code=303)


def _save_config_or_redirect(
    cfg: AppConfig, path: Path, *, error_target: str
) -> RedirectResponse | None:
    """Return a friendly redirect instead of HTTP 500 when the config file is unwritable."""
    try:
        save_app_config(cfg, path)
    except OSError:
        logger.exception("Failed to write application config")
        return _config_write_redirect(error_target)
    return None


def _lang(request: Request) -> str:
    return resolve_lang(
        cookie=request.cookies.get(LANG_COOKIE),
        accept_language=request.headers.get("accept-language"),
        default=str(getattr(request.app.state, "default_lang", DEFAULT_LANG)),
    )


def _theme(request: Request) -> str:
    raw = (request.cookies.get(THEME_COOKIE) or "dark").lower()
    return "light" if raw == "light" else "dark"


def _resolve_ui_view(request: Request, cfg: AppConfig | None) -> str:
    raw = request.cookies.get(VIEW_COOKIE)
    if raw in ("simple", "pro"):
        return raw
    if cfg is not None:
        return cfg.ui.view
    return "simple"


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
    ui_view = extra.get("ui_view")
    if ui_view is None:
        ui_view = _resolve_ui_view(request, cfg)
    out = {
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
        "error_text": _format_error_text(error_raw, lang, request),
        "cfg": cfg,
        "ui_view": ui_view,
        "skip_reason_i18n_key": skip_reason_i18n_key,
        "symbol_icon_url": symbol_icon_url,
        **extra,
    }
    if "header_indicators" not in out and cfg is not None:
        try:
            from signalpilot.gui.botctl import BotController as _Bot
            from signalpilot.gui.risk_ux import header_indicators as _hdr

            bot = extra.get("bot") or _Bot(request.app.state.data_dir).status()
            glance = extra.get("glance")
            conn = storage.connect(cfg.db_path)
            try:
                storage.init_schema(conn)
                if glance is None:
                    risk = storage.load_risk_state(conn)
                    glance = operator_glance(conn, cfg=cfg, bot=bot, killed=risk.killed)
                    out["glance"] = glance
                out["header_indicators"] = _hdr(cfg=cfg, bot=bot, glance=glance, conn=conn)
            finally:
                conn.close()
        except Exception:  # noqa: BLE001
            out.setdefault("header_indicators", None)
    return out


def _format_error_text(error_raw: str | None, lang: str, request: Request) -> str | None:
    if not error_raw or error_raw not in _ERROR_KEYS:
        return None
    text = t(_ERROR_KEYS[error_raw], lang)
    if "{reason}" in text:
        reason = (request.query_params.get("reason") or "").strip()[:200]
        text = text.format(reason=reason or "—")
    return text


def _need_auth(request: Request) -> RedirectResponse | None:
    if is_authenticated(request, auth_required=bool(request.app.state.auth_required)):
        return None
    return RedirectResponse("/login?error=auth", status_code=303)


# POST-only form actions. A GET (including ?error=csrf) must never yield JSON 405.
POST_ONLY_FORM_TARGETS: dict[str, str] = {
    "/logout": "/login",
    "/simple/start": "/",
    "/control/start": "/",
    "/control/stop": "/",
    "/control/kill": "/",
    "/test-connection": "/",
    "/control/pause-l1": "/system/emergency",
    "/control/resume-l1": "/system/emergency",
    "/control/emergency/l2": "/system/emergency",
    "/control/emergency/l3": "/system/emergency",
    "/system/updates/check": "/system/updates",
    "/system/updates/apply": "/system/updates",
    "/system/telegram/save": "/system/telegram",
    "/system/telegram/test": "/system/telegram",
    "/risk/preview": "/risk",
    "/system/positions/close": "/system/positions",
    "/system/unknown/review": "/system/unknown",
}


def safe_get_for_post_form(path: str, *, error: str | None = None) -> str:
    """Return the HTML page a mistaken GET or CSRF failure should show."""
    key = path.rstrip("/") or "/"
    target = POST_ONLY_FORM_TARGETS.get(key, key)
    if error == "csrf":
        return f"{target}?error=csrf" if "?" not in target else f"{target}&error=csrf"
    return target


def redirect_post_only_form_get(request: Request) -> RedirectResponse:
    """GET handler for POST-only forms: redirect to a safe page, do not mutate state."""
    return RedirectResponse(
        safe_get_for_post_form(request.url.path, error=request.query_params.get("error")),
        status_code=303,
    )


def _check_csrf(request: Request, token: str | None) -> RedirectResponse | None:
    if validate_csrf(request, token):
        return None
    path = request.url.path
    key = path.rstrip("/") or "/"
    if key in POST_ONLY_FORM_TARGETS:
        return RedirectResponse(safe_get_for_post_form(path, error="csrf"), status_code=303)
    return RedirectResponse(f"{path}?error=csrf", status_code=303)


def _paths(request: Request) -> tuple[Path, Path, Path]:
    root: Path = request.app.state.root
    config_path: Path = request.app.state.config_path
    data_dir: Path = request.app.state.data_dir
    return root, config_path, data_dir


def _audit_event(
    request: Request,
    *,
    action: str,
    category: str,
    detail: str | None = None,
    reason: str | None = None,
    source: str = "dashboard",
    actor: str = "admin",
) -> None:
    """Best-effort audit write; never breaks the operator action."""
    try:
        _, config_path, data_dir = _paths(request)
        cfg = load_app_config(config_path if config_path.is_file() else None)
        conn = db_conn_for_cfg(cfg, data_dir)
        try:
            append_operator_audit(
                conn,
                action=action,
                category=category,
                actor=actor,
                source=source,
                detail=detail,
                reason=reason,
            )
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        logger.exception("failed to write operator audit action=%s", action)


def _status_payload(request: Request) -> dict[str, Any]:
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    bot = BotController(data_dir).status()
    positions: list[dict[str, Any]] = []
    orders: list[dict[str, Any]] = []
    processed_signals_count = 0
    pnl = 0.0
    equity_hw: float | None = None
    killed = False
    kill_reason: str | None = None
    signal_cards: list[dict[str, Any]] = []
    assert cfg.db_path is not None
    conn = storage.connect(cfg.db_path)
    try:
        storage.init_schema(conn)
        positions = storage.list_open_positions(conn)
        from signalpilot.gui.orders_view import live_open_orders

        orders = live_open_orders(conn)
        processed_signals_count = storage.count_processed_signals(conn)
        risk = storage.load_risk_state(conn)
        pnl = risk.session_realized_pnl
        equity_hw = risk.equity_high_water
        killed = risk.killed
        kill_reason = risk.reason
        glance = operator_glance(conn, cfg=cfg, bot=bot, killed=killed)
        stats = beginner_stats(conn, session_pnl=pnl)
        signal_cards = build_signal_cards(conn, limit=50)
        perf_view = build_performance_view(
            conn,
            cfg=cfg,
            risk=risk,
            stats=stats,
            positions=positions,
            orders=orders,
        )
        if perf_view.use_exchange_pnl and perf_view.exchange_synced:
            stats = {
                **stats,
                "total_profit": perf_view.total_profit or 0.0,
                "total_loss": perf_view.total_loss or 0.0,
                "tp_hits": perf_view.tp_hits,
                "has_history": perf_view.has_history,
            }
        tile_pnl = perf_view.session_pnl if perf_view.session_pnl is not None else pnl
        if (
            perf_view.use_exchange_pnl
            and perf_view.exchange_synced
            and perf_view.session_pnl is not None
        ):
            pnl = perf_view.session_pnl  # real exchange realized PnL (display only)
        result_tiles = simple_result_tiles(
            conn,
            session_pnl=tile_pnl,
            stats=stats,
            open_positions=len(positions),
        )
    finally:
        conn.close()
    try:
        probe = probe_cached(request, cfg, request.app.state.env_path)
    except Exception:  # noqa: BLE001
        probe = None
    balance = balance_summary(
        cfg,
        probe,
        session_pnl=pnl,
        equity_high_water=equity_hw,
        has_history=bool(stats.get("has_history")),
    )
    raw_balance = balance.get("amount")
    perf_view = replace(
        perf_view,
        balance_amount=None if raw_balance is None else float(raw_balance),
        balance_label_key=str(balance.get("label_key") or "") or None,
        balance_unavailable=bool(balance.get("unavailable", raw_balance is None)),
    )
    connections = connection_summaries(probe)
    preset_selected = bool(cfg.ui.preset)
    masks = secret_masks(request.app.state.env_path)
    pro_steps = pro_quickstart_steps(
        connections=connections,
        bot_running=bool(bot.running),
        preset_selected=preset_selected,
        masks=masks,
        cfg=cfg,
    )
    win_rate = perf_view.win_rate
    _risk_pack = _header_and_risk(request, cfg, bot, glance, balance)
    return {
        "cfg": cfg,
        "bot": bot,
        "positions": positions,
        "orders": orders,
        "processed_signals_count": processed_signals_count,
        "pnl": pnl,
        "equity_hw": equity_hw,
        "killed": killed,
        "kill_reason": kill_reason,
        "glance": glance,
        "stats": stats,
        "balance": balance,
        "connections": connections,
        "result_tiles": result_tiles,
        "signal_cards": signal_cards,
        "pro_steps": pro_steps,
        "watch_symbols": watch_symbols(cfg, positions),
        "win_rate": win_rate,
        "ticker_symbols": ("BTC/USDT", "ETH/USDT", "BNB/USDT"),
        "perf_view": perf_view,
        "header_indicators": _risk_pack[0],
        "risk_screen": _risk_pack[1],
        "risk_breakdown": _risk_pack[2],
    }


def _header_and_risk(
    request: Request,
    cfg: AppConfig,
    bot: Any,
    glance: dict[str, Any],
    balance: dict[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    from signalpilot.gui.risk_ux import header_indicators, risk_breakdown, risk_first_screen

    conn = storage.connect(cfg.db_path)
    try:
        storage.init_schema(conn)
        header = header_indicators(cfg=cfg, bot=bot, glance=glance, conn=conn)
        screen = risk_first_screen(conn, cfg=cfg, glance=glance, balance=balance)
        breakdown = risk_breakdown(conn, cfg=cfg)
    finally:
        conn.close()
    return header, screen, breakdown


def _simple_wizard_fields(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    cfg = payload["cfg"]
    lang = _lang(request)
    setup_tip_key = venue_setup_tip_key(cfg)
    preset_ids = list_preset_ids()
    presets = [
        {
            "id": pid,
            "title_key": f"preset_{pid}_title",
            "desc_key": f"preset_{pid}_desc",
            "limits_key": f"preset_{pid}_limits",
        }
        for pid in preset_ids
    ]
    if cfg.ui.preset in preset_ids:
        selected = cfg.ui.preset
    elif "paper_practice" in preset_ids:
        selected = "paper_practice"
    else:
        selected = preset_ids[0] if preset_ids else None
    masks = secret_masks(request.app.state.env_path)
    featured = ("kucoin", "binance", "bybit", "okx", "bitget")
    venue_order = list(featured) + [v for v in SUPPORTED_VENUES if v not in featured]
    setup_steps = setup_checklist_steps(
        masks=masks,
        connections=payload["connections"],
        bot_running=bool(payload["bot"].running),
        preset_selected=bool(cfg.ui.preset),
    )
    return {
        "presets": presets,
        "selected_preset": selected,
        "live_phrase": LIVE_CONFIRM_PHRASE,
        "masks": masks,
        "venue_tip_text": t(setup_tip_key, lang) if setup_tip_key else "",
        "kucoin_spot_tip": t("tip_kucoin_spot", lang),
        "kucoin_swap_tip": t("tip_kucoin_swap", lang),
        "venue_tiles": venue_order,
        "setup_steps": setup_steps,
    }


def _system_template(request: Request, name: str, **extra: Any) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    payload = _status_payload(request)
    payload.update(extra)
    payload["ui_view"] = "pro"
    return templates.TemplateResponse(
        request,
        name,
        _ctx(request, **payload),
    )


@router.get("/healthz")
def healthz(request: Request) -> dict[str, str | float | bool]:
    """Liveness probe — no auth, no secrets."""
    out: dict[str, str | float | bool] = {"status": "ok"}
    data_dir = getattr(request.app.state, "data_dir", None)
    if data_dir is not None:
        from signalpilot.execution.trader_heartbeat import heartbeat_age_seconds, heartbeat_path
        from signalpilot.gui.botctl import BotController

        age = heartbeat_age_seconds(heartbeat_path(Path(data_dir)))
        trader_expected = BotController(Path(data_dir)).status().running
        if age is not None:
            out["trader_heartbeat_age_seconds"] = round(age, 1)
        out["trader_stale"] = bool(trader_expected and (age is None or age > 180.0))
    return out


def _safe_return_path(request: Request) -> str:
    """Stay on this app. Protocol-relative referers must not redirect away."""
    referer = request.headers.get("referer") or "/"
    dest = "/"
    if referer.startswith("/") and not referer.startswith("//"):
        dest = referer
    elif referer.startswith("http://") or referer.startswith("https://"):
        from urllib.parse import urlparse

        parsed = urlparse(referer)
        req_host = (request.url.netloc or "").lower()
        ref_host = (parsed.netloc or "").lower()
        if req_host and ref_host and ref_host != req_host:
            return "/"
        dest = parsed.path or "/"
        if parsed.query:
            dest = f"{dest}?{parsed.query}"
    path_part = dest.split("?", 1)[0]
    if (
        not dest.startswith("/")
        or dest.startswith("//")
        or "\\" in dest
        or ":" in path_part
        or "\n" in dest
        or "\r" in dest
        or "\0" in dest
    ):
        return "/"
    return dest


def _resolve_lang_code(code: str) -> str:
    primary = code.split("-", 1)[0].lower()
    if is_supported(primary) or primary.startswith("zh"):
        return normalize_lang(code)
    return DEFAULT_LANG


def _lang_cookie_response(request: Request, lang: str) -> RedirectResponse:
    resp = RedirectResponse(_safe_return_path(request), status_code=303)
    resp.set_cookie(
        LANG_COOKIE,
        lang,
        max_age=180 * 24 * 60 * 60,
        httponly=False,
        samesite="lax",
    )
    return resp


@router.get("/lang/{code}")
def set_lang(request: Request, code: str) -> RedirectResponse:
    """Guest-safe language switcher: sets cookie and redirects safely, never mutates server
    state."""
    return _lang_cookie_response(request, _resolve_lang_code(code))


@router.post("/lang/{code}")
def set_lang_persist(
    request: Request,
    code: str,
    csrf_token: str = Form(""),
) -> Response:
    """Authenticated language switcher: validates CSRF and persists operator Telegram language."""
    denied = _need_auth(request)
    if denied:
        return denied
    if not validate_csrf(request, csrf_token):
        return Response("Invalid CSRF token", status_code=403)
    lang = _resolve_lang_code(code)
    resp = _lang_cookie_response(request, lang)
    data_dir = getattr(request.app.state, "data_dir", None)
    if data_dir is not None:
        try:
            from signalpilot.notify.telegram_lang import set_operator_language

            config_path: Path = request.app.state.config_path
            cfg = load_app_config(config_path if config_path.is_file() else None)
            chat_ids = list(cfg.notifications.telegram_chat_ids or [])
            set_operator_language(data_dir, lang, chat_ids)
        except Exception:
            logger.warning("could not persist dashboard language for telegram", exc_info=True)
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
def login_page(request: Request) -> Any:
    data_dir = request.app.state.data_dir
    auth_required = bool(request.app.state.auth_required)
    if password_is_set(data_dir) and is_authenticated(request, auth_required=auth_required):
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(
        request,
        "login.html",
        _ctx(
            request,
            password_set=password_is_set(data_dir),
            gui_username=GUI_USERNAME,
            ui_view="pro",
        ),
    )


@router.post("/login")
def login_submit(
    request: Request,
    csrf_token: str = Form(...),
    username: str = Form(""),
    password: str = Form(""),
    new_password: str = Form(""),
    confirm_password: str = Form(""),
) -> RedirectResponse:
    bad = _check_csrf(request, csrf_token)
    if bad:
        return bad
    data_dir: Path = request.app.state.data_dir
    ip = client_ip(request)
    if is_login_locked(ip):
        _audit_event(
            request, action="login_fail", category="auth", detail=f"lockout ip={ip}", source="login"
        )
        return RedirectResponse("/login?error=lockout", status_code=303)
    if not password_is_set(data_dir):
        if not verify_username(username):
            record_login_failure(ip)
            _audit_event(
                request,
                action="login_fail",
                category="auth",
                detail=f"bad_username ip={ip}",
                source="login",
            )
            return RedirectResponse("/login?error=wrong", status_code=303)
        chosen = (new_password or password).strip()
        confirm = (confirm_password or new_password or password).strip()
        if chosen != confirm:
            return RedirectResponse("/login?error=confirm", status_code=303)
        try:
            set_password(data_dir, chosen)
        except ValueError:
            return RedirectResponse("/login?error=password", status_code=303)
        clear_login_failures(ip)
        mark_authenticated(request)
        _audit_event(
            request, action="login_ok", category="auth", detail="password_set", source="login"
        )
        return RedirectResponse("/?flash=saved", status_code=303)
    if not verify_username(username):
        record_login_failure(ip)
        _audit_event(
            request,
            action="login_fail",
            category="auth",
            detail=f"bad_username ip={ip}",
            source="login",
        )
        return RedirectResponse("/login?error=wrong", status_code=303)
    if verify_password(data_dir, password):
        clear_login_failures(ip)
        mark_authenticated(request)
        _audit_event(request, action="login_ok", category="auth", detail=f"ip={ip}", source="login")
        return RedirectResponse("/", status_code=303)
    record_login_failure(ip)
    _audit_event(
        request,
        action="login_fail",
        category="auth",
        detail=f"bad_password ip={ip}",
        source="login",
    )
    return RedirectResponse("/login?error=wrong", status_code=303)


@router.get("/logout")
def logout_get(request: Request) -> RedirectResponse:
    """A mistaken GET must not return JSON 405; the session is not cleared."""
    return redirect_post_only_form_get(request)


@router.post("/logout")
def logout(request: Request, csrf_token: str = Form(...)) -> RedirectResponse:
    bad = _check_csrf(request, csrf_token)
    if bad:
        return bad
    clear_session(request)
    _audit_event(request, action="logout", category="auth", source="login")
    return RedirectResponse("/login", status_code=303)


@router.get("/view/{name}")
def set_ui_view(request: Request, name: str) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    view = "pro" if name == "pro" else "simple"
    resp = RedirectResponse(_safe_return_path(request), status_code=303)
    resp.set_cookie(
        VIEW_COOKIE,
        view,
        max_age=VIEW_COOKIE_MAX_AGE,
        httponly=False,
        samesite="lax",
    )
    _, config_path, _ = _paths(request)
    if config_path.is_file():
        try:
            cfg = load_app_config(config_path)
            data = cfg.model_dump(mode="json")
            data.setdefault("ui", {})
            data["ui"]["view"] = view
            cfg = AppConfig.model_validate(data)
            save_app_config(cfg, config_path)
        except Exception:  # noqa: BLE001
            pass
    return resp


@router.get("/", response_class=HTMLResponse, response_model=None)
def status_page(request: Request) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    payload = _status_payload(request)
    cfg = payload["cfg"]
    ui_view = _resolve_ui_view(request, cfg)
    if ui_view == "simple":
        env_path: Path = request.app.state.env_path
        setup_complete = is_simple_setup_complete(cfg, env_path)
        editing = request.query_params.get("edit") == "1"
        if setup_complete and not editing:
            return templates.TemplateResponse(
                request,
                "simple_account.html",
                _ctx(
                    request,
                    **payload,
                    ui_view="simple",
                    setup_complete=True,
                    skip_reason_i18n_key=skip_reason_i18n_key,
                ),
            )
        wizard_ctx = _simple_wizard_fields(request, payload)
        return templates.TemplateResponse(
            request,
            "simple.html",
            _ctx(request, **payload, ui_view="simple", **wizard_ctx),
        )
    return templates.TemplateResponse(
        request,
        "status.html",
        _ctx(request, **payload, ui_view="pro"),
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


@router.get("/partials/operator-safety", response_class=HTMLResponse, response_model=None)
def operator_safety_partial(request: Request) -> Any:
    """Authenticated read-only operator safety & header indicators partial (A02/A03/A08)."""
    denied = _need_auth(request)
    if denied:
        return denied
    return templates.TemplateResponse(
        request,
        "partials/operator_safety.html",
        _ctx(request, **_status_payload(request)),
    )


@router.get("/setup", response_class=HTMLResponse, response_model=None)
def setup_page(request: Request) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    _, config_path, _ = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    if _resolve_ui_view(request, cfg) == "simple":
        payload = _status_payload(request)
        wizard_ctx = _simple_wizard_fields(request, payload)
        return templates.TemplateResponse(
            request,
            "simple_setup.html",
            _ctx(request, **payload, ui_view="simple", **wizard_ctx),
        )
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
            ui_view="pro",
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
    failed = _save_config_or_redirect(cfg, config_path, error_target="/setup")
    if failed:
        return failed
    try:
        save_secrets_from_form(
            mtb_key=mtb_key or None,
            exchange_key=exchange_key or None,
            exchange_secret=exchange_secret or None,
            passphrase=passphrase or None,
            uid=uid or None,
            env_path=request.app.state.env_path,
        )
    except OSError:
        logger.exception("Failed to write env settings")
        return _config_write_redirect("/setup")
    _audit_event(request, action="config_change", category="changes", detail="setup saved")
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
        _ctx(request, cfg=cfg, ui_view="pro", caps=caps, live_phrase=LIVE_CONFIRM_PHRASE),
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
    failed = _save_config_or_redirect(cfg, config_path, error_target="/mode")
    if failed:
        return failed
    _audit_event(request, action="config_change", category="changes", detail="mode saved")
    return RedirectResponse("/mode?flash=saved", status_code=303)


@router.get("/risk", response_class=HTMLResponse, response_model=None)
def risk_page(request: Request) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    _, config_path, _ = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    from signalpilot.risk.safe_defaults import risk_guards_panel

    return templates.TemplateResponse(
        request,
        "risk.html",
        _ctx(
            request,
            cfg=cfg,
            ui_view="pro",
            risk_guards=risk_guards_panel(cfg),
            risk_editor=__import__(
                "signalpilot.gui.risk_ux", fromlist=["risk_editor_state"]
            ).risk_editor_state(cfg),
        ),
    )


@router.post("/risk")
def risk_save(
    request: Request,
    csrf_token: str = Form(...),
    risk_pct: float = Form(...),
    leverage: int = Form(...),
    margin_mode: str = Form(...),
    max_concurrent_positions: int = Form(...),
    max_positions_per_symbol: int = Form(...),
    max_portfolio_risk_pct: float = Form(...),
    daily_loss_limit_pct: float = Form(...),
    weekly_loss_limit_pct: float = Form(...),
    max_drawdown_pct: float = Form(...),
    on_daily_limit: str = Form(...),
    flatten_on_kill: str | None = Form(None),
    confirm_risky: str | None = Form(None),
) -> RedirectResponse:
    denied = _need_auth(request)
    if denied:
        return denied
    bad = _check_csrf(request, csrf_token)
    if bad:
        return bad
    root, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)

    if leverage < 1 or leverage > 20:
        return RedirectResponse("/risk?error=risk_invalid", status_code=303)
    if risk_pct <= 0.0 or risk_pct > 5.0:
        return RedirectResponse("/risk?error=risk_invalid", status_code=303)
    if margin_mode not in ("isolated", "cross"):
        return RedirectResponse("/risk?error=risk_invalid", status_code=303)
    if on_daily_limit not in ("stop_new", "flatten"):
        return RedirectResponse("/risk?error=risk_invalid", status_code=303)
    if max_concurrent_positions < 1 or max_positions_per_symbol < 1:
        return RedirectResponse("/risk?error=risk_invalid", status_code=303)
    for cap in (
        max_portfolio_risk_pct,
        daily_loss_limit_pct,
        weekly_loss_limit_pct,
        max_drawdown_pct,
    ):
        if cap < 0.0 or cap > 100.0:
            return RedirectResponse("/risk?error=risk_invalid", status_code=303)

    risky = risk_settings_are_risky(
        cfg,
        leverage=leverage,
        margin_mode=margin_mode,
        risk_pct=risk_pct,
        max_portfolio_risk_pct=max_portfolio_risk_pct,
        daily_loss_limit_pct=daily_loss_limit_pct,
        weekly_loss_limit_pct=weekly_loss_limit_pct,
        max_drawdown_pct=max_drawdown_pct,
    )
    if risky and not confirm_risky:
        return RedirectResponse("/risk?error=risk_confirm", status_code=303)

    try:
        new_cfg = apply_risk_form(
            cfg,
            leverage=leverage,
            margin_mode=margin_mode,
            risk_pct=risk_pct,
            max_concurrent_positions=max_concurrent_positions,
            max_positions_per_symbol=max_positions_per_symbol,
            max_portfolio_risk_pct=max_portfolio_risk_pct,
            daily_loss_limit_pct=daily_loss_limit_pct,
            weekly_loss_limit_pct=weekly_loss_limit_pct,
            max_drawdown_pct=max_drawdown_pct,
            flatten_on_kill=bool(flatten_on_kill),
            on_daily_limit=on_daily_limit,
        )
    except Exception:
        logger.exception("invalid risk form payload")
        return RedirectResponse("/risk?error=risk_invalid", status_code=303)
    failed = _save_config_or_redirect(new_cfg, config_path, error_target="/risk")
    if failed:
        return failed

    reload = BotController(data_dir).reload_running_trader(config_path, mode=new_cfg.mode, cwd=root)
    detail = "risk settings saved"
    flash = "saved"
    if reload == "reloaded":
        flash = "risk_saved_reloaded"
        detail = "risk settings saved; worker reloaded"
    elif reload == "reload_failed":
        flash = "risk_saved_reload_failed"
        detail = "risk settings saved; worker reload failed"
    elif reload == "idle":
        flash = "risk_saved_worker_stopped"
        detail = "risk settings saved (worker stopped)"

    _audit_event(request, action="config_change", category="changes", detail=detail)
    return RedirectResponse(f"/risk?flash={flash}", status_code=303)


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
            ui_view="pro",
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
    follow_api: str | None = Form(None),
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
        follow_api=bool(follow_api),
    )
    failed = _save_config_or_redirect(cfg, config_path, error_target="/filters")
    if failed:
        return failed
    _audit_event(request, action="config_change", category="changes", detail="signal filters saved")
    return RedirectResponse("/filters?flash=saved", status_code=303)


@router.post("/simple/start")
def simple_start(
    request: Request,
    csrf_token: str = Form(...),
    preset_id: str = Form(""),
    run_mode: str = Form("paper"),
    start_action: str = Form("selected"),
    exchange: str = Form(""),
    mtb_key: str = Form(""),
    exchange_key: str = Form(""),
    exchange_secret: str = Form(""),
    passphrase: str = Form(""),
    uid: str = Form(""),
    live_confirm: str = Form(""),
    no_withdrawal: str | None = Form(None),
) -> RedirectResponse:
    denied = _need_auth(request)
    if denied:
        return denied
    bad = _check_csrf(request, csrf_token)
    if bad:
        return bad
    if not preset_id.strip() or preset_id not in list_preset_ids():
        return RedirectResponse("/?error=preset", status_code=303)
    mode_choice = run_mode if run_mode in ("paper", "live") else "paper"
    if start_action == "paper":
        mode_choice = "paper"
    root, config_path, data_dir = _paths(request)
    env_path: Path = request.app.state.env_path
    cfg = load_app_config(config_path if config_path.is_file() else None)
    if exchange.strip() in SUPPORTED_VENUES:
        cfg = merge_setup_into_config(
            cfg, exchange=exchange.strip(), market_type=cfg.exchange.market_type
        )
    try:
        save_secrets_from_form(
            mtb_key=mtb_key or None,
            exchange_key=exchange_key or None,
            exchange_secret=exchange_secret or None,
            passphrase=passphrase or None,
            uid=uid or None,
            env_path=env_path,
        )
    except OSError:
        logger.exception("Failed to write env settings")
        return _config_write_redirect("/")
    if mode_choice == "live":
        if live_confirm.strip() != LIVE_CONFIRM_PHRASE:
            return RedirectResponse("/?error=live", status_code=303)
        if not no_withdrawal:
            return RedirectResponse("/?error=withdraw", status_code=303)
        if not trading_keys_ready(env_path, cfg):
            return RedirectResponse("/?error=keys_live", status_code=303)
    try:
        cfg = apply_preset(cfg, preset_id, mode=mode_choice)
    except Exception:  # noqa: BLE001
        return RedirectResponse("/?error=preset", status_code=303)
    if mode_choice == "live":
        data = cfg.model_dump(mode="json")
        data["exchange"]["i_confirm_no_withdrawal_permission"] = True
        cfg = AppConfig.model_validate(data)
    cfg = mark_setup_complete(cfg)
    try:
        if not config_path.is_file():
            config_path.parent.mkdir(parents=True, exist_ok=True)
        save_app_config(cfg, config_path)
    except OSError:
        logger.exception("Failed to write application config")
        return _config_write_redirect("/")
    started = BotController(data_dir).start(config_path, mode=cfg.mode, cwd=root)
    if not started.running:
        _audit_event(
            request,
            action="worker_start_failed",
            category="system",
            detail=f"mode={cfg.mode.value}",
            source="dashboard",
        )
        return RedirectResponse("/?error=start_failed", status_code=303)
    _audit_event(
        request,
        action="worker_start",
        category="system",
        detail=f"mode={cfg.mode.value}",
        source="dashboard",
    )
    flash = "started"
    if mode_choice == "paper" and not trading_keys_ready(env_path, cfg):
        flash = "started_keys_warn"
    return RedirectResponse(f"/?flash={flash}", status_code=303)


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
        failed = _save_config_or_redirect(load_app_config(None), config_path, error_target="/")
        if failed:
            return failed
    cfg = load_app_config(config_path)
    started = BotController(data_dir).start(config_path, mode=cfg.mode, cwd=root)
    if not started.running:
        _audit_event(
            request,
            action="worker_start_failed",
            category="system",
            detail=f"mode={cfg.mode.value}",
            source="dashboard",
        )
        return RedirectResponse("/?error=start_failed", status_code=303)
    _audit_event(
        request,
        action="worker_start",
        category="system",
        detail=f"mode={cfg.mode.value}",
        source="dashboard",
    )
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
    stopped = BotController(data_dir).stop()
    if stopped.running:
        _audit_event(request, action="worker_stop_failed", category="errors", source="dashboard")
        return RedirectResponse("/?error=stop_failed", status_code=303)
    _audit_event(request, action="worker_stop", category="system", source="dashboard")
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
    status_after = BotController(data_dir).stop()
    if status_after.running:
        _audit_event(
            request, action="worker_kill_stop_failed", category="errors", source="dashboard"
        )
        return RedirectResponse("/?error=kill_stop_failed", status_code=303)
    _audit_event(request, action="worker_kill", category="changes", source="dashboard")
    return RedirectResponse("/?flash=killed", status_code=303)


@router.post("/test-connection")
def test_connection_route(request: Request, csrf_token: str = Form(...)) -> Any:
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
        _ctx(request, ui_view="pro", log_text=log_text, log_has_content=bool(log_text.strip())),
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
        append_operator_audit(
            conn,
            action="pause_l1",
            category="changes",
            actor="admin",
            source="dashboard",
            detail="L1 pause — new entries blocked",
        )
    finally:
        conn.close()
    return RedirectResponse("/system/emergency?flash=saved", status_code=303)


@router.post("/control/resume-l1")
def control_resume_l1(request: Request, csrf_token: str = Form(...)) -> RedirectResponse:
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
        ok = EmergencyEngine(conn).clear_level_1(actor="admin", source="dashboard")
    finally:
        conn.close()
    if not ok:
        return RedirectResponse("/system/emergency?error=emergency_confirm", status_code=303)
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
    return _system_template(
        request,
        "system/regime.html",
        regime=regime,
        regime_view=build_regime_view(regime),
    )


@router.get("/system/positions", response_class=HTMLResponse, response_model=None)
def system_positions(request: Request) -> Any:
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    tab = "history" if request.query_params.get("tab") == "history" else "open"
    extra: dict[str, Any] = {"positions_tab": tab}
    if tab == "history":
        try:
            page_num = int(request.query_params.get("page") or "1")
        except ValueError:
            page_num = 1
        conn = db_conn_for_cfg(cfg, data_dir)
        try:
            extra.update(closed_positions_page(conn, page=page_num))
        finally:
            conn.close()
    else:
        conn = db_conn_for_cfg(cfg, data_dir)
        try:
            extra["history_total"] = int(
                conn.execute(
                    "SELECT COUNT(*) FROM positions WHERE LOWER(COALESCE(status,'')) "
                    "NOT IN ('open','unprotected','protected','partially_closed')"
                ).fetchone()[0]
            )
        finally:
            conn.close()
    return _system_template(request, "system/positions.html", **extra)


def _safe_close_redirect(next_path: str, *, query: str) -> RedirectResponse:
    allowed = {"/", "/system/positions"}
    target = next_path if next_path in allowed else "/system/positions"
    if query.startswith("?"):
        dest = f"{target}{query}"
    else:
        dest = f"{target}?{query}"
    return RedirectResponse(dest, status_code=303)


@router.get("/system/positions/stop-all")
def system_positions_stop_all_get(request: Request) -> RedirectResponse:
    denied = _need_auth(request)
    if denied:
        return denied
    return redirect_post_only_form_get(request)


@router.post("/system/positions/stop-all")
def system_positions_stop_all(
    request: Request,
    csrf_token: str = Form(...),
    next: str = Form("/system/positions"),
) -> RedirectResponse:
    denied = _need_auth(request)
    if denied:
        return denied
    bad = _check_csrf(request, csrf_token)
    if bad:
        return bad
    nxt = (next or "/system/positions").strip() or "/system/positions"
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    load_env_file(request.app.state.env_path)
    conn = db_conn_for_cfg(cfg, data_dir)
    try:
        from signalpilot.execution.operator_close import stop_all_open_trades

        result = stop_all_open_trades(cfg=cfg, conn=conn, actor="admin", source="dashboard")
    finally:
        conn.close()
    if result.get("ok"):
        return _safe_close_redirect(nxt, query="flash=stop_all")
    if result.get("halted"):
        return _safe_close_redirect(nxt, query="flash=stop_all_partial")
    return _safe_close_redirect(nxt, query="error=stop_all_failed")


@router.get("/system/positions/close")
def system_positions_close_get(request: Request) -> RedirectResponse:
    denied = _need_auth(request)
    if denied:
        return denied
    return redirect_post_only_form_get(request)


@router.post("/system/positions/close")
def system_positions_close(
    request: Request,
    csrf_token: str = Form(...),
    signal_id: str = Form(""),
    next: str = Form("/system/positions"),
) -> RedirectResponse:
    denied = _need_auth(request)
    if denied:
        return denied
    bad = _check_csrf(request, csrf_token)
    if bad:
        return bad
    sid = (signal_id or "").strip()
    nxt = (next or "/system/positions").strip() or "/system/positions"
    if not sid:
        return _safe_close_redirect(nxt, query="error=close_no_signal")
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    load_env_file(request.app.state.env_path)
    conn = db_conn_for_cfg(cfg, data_dir)
    try:
        result = close_open_signal(
            cfg=cfg,
            conn=conn,
            signal_id=sid,
            actor="admin",
            source="dashboard",
        )
    finally:
        conn.close()
    if result.get("ok"):
        return _safe_close_redirect(nxt, query="flash=closed")
    reason = str(result.get("reason") or "close_failed")
    if reason in {"not_found", "already_closed", "missing_signal_id"}:
        return _safe_close_redirect(nxt, query="error=close_missing")
    from urllib.parse import quote

    return _safe_close_redirect(nxt, query=f"error=close_failed&reason={quote(reason, safe='')}")


@router.get("/system/performance", response_class=HTMLResponse, response_model=None)
def system_performance(request: Request) -> Any:
    return _system_template(request, "system/performance.html")


@router.get("/system/orders", response_class=HTMLResponse, response_model=None)
def system_orders(request: Request) -> Any:
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    raw_filter = (request.query_params.get("filter") or "all").strip().lower()
    try:
        page_num = int(request.query_params.get("page") or "1")
    except ValueError:
        page_num = 1
    conn = db_conn_for_cfg(cfg, data_dir)
    try:
        page = build_orders_page(conn, raw_filter, page=page_num)
    finally:
        conn.close()
    return _system_template(request, "system/orders.html", **page)


@router.get("/system/signals", response_class=HTMLResponse, response_model=None)
def system_signals_inbox(request: Request) -> Any:
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    try:
        page_num = int(request.query_params.get("page") or "1")
    except ValueError:
        page_num = 1
    conn = db_conn_for_cfg(cfg, data_dir)
    try:
        inbox = build_signals_inbox_page(conn, page=page_num)
    finally:
        conn.close()
    return _system_template(
        request,
        "system/signals.html",
        skip_reason_i18n_key=skip_reason_i18n_key,
        **inbox,
    )


@router.get("/system/queue", response_class=HTMLResponse, response_model=None)
def system_queue(request: Request) -> Any:
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    conn = db_conn_for_cfg(cfg, data_dir)
    try:
        counts = queue_signal_counts(conn)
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
        raw_rows = storage.list_orders_with_status(
            conn, "unknown"
        ) + storage.list_orders_with_status(conn, "UNKNOWN")
        from signalpilot.execution.unknown_explain import enrich_unknown_rows

        rows = enrich_unknown_rows(conn, raw_rows)
    finally:
        conn.close()
    return _system_template(request, "system/unknown.html", unresolved=unresolved, rows=rows)


@router.get("/system/unknown/review")
def system_unknown_review_get(request: Request) -> RedirectResponse:
    denied = _need_auth(request)
    if denied:
        return denied
    return redirect_post_only_form_get(request)


@router.post("/system/unknown/review")
def system_unknown_review(
    request: Request,
    csrf_token: str = Form(...),
    client_order_id: str = Form(""),
) -> RedirectResponse:
    denied = _need_auth(request)
    if denied:
        return denied
    bad = _check_csrf(request, csrf_token)
    if bad:
        return bad
    cid = (client_order_id or "").strip()
    if not cid:
        return RedirectResponse("/system/unknown?error=unknown_missing", status_code=303)
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    load_env_file(request.app.state.env_path)
    from signalpilot.execution.reconcile_unknown import review_unknown_order

    conn = db_conn_for_cfg(cfg, data_dir)
    adapter = None
    try:
        try:
            secrets = load_secrets(
                require_mtb=False, require_exchange=cfg.mode.value in {"live", "testnet"}
            )
            adapter = create_adapter(cfg, secrets)
            if hasattr(adapter, "connect"):
                adapter.connect()
        except SecretsError as exc:
            from urllib.parse import quote as _quote

            return RedirectResponse(
                f"/system/unknown?error=unknown_review_failed&reason={_quote(str(exc), safe='')}",
                status_code=303,
            )
        result = review_unknown_order(conn, adapter, cid)
        from signalpilot.operator_audit import append_operator_audit

        append_operator_audit(
            conn,
            action="unknown_order_review",
            category="trading",
            actor="admin",
            source="dashboard",
            detail=cid,
            reason=str(result.get("outcome") or result.get("reason") or ""),
        )
    finally:
        if adapter is not None and hasattr(adapter, "close"):
            try:
                adapter.close()
            except Exception:
                pass
        conn.close()
    if not result.get("ok"):
        reason = str(result.get("reason") or "review_failed")
        if reason in {"not_found", "missing_client_order_id", "not_unknown"}:
            return RedirectResponse("/system/unknown?error=unknown_missing", status_code=303)
        from urllib.parse import quote as _quote

        err = result.get("error") or reason
        return RedirectResponse(
            f"/system/unknown?error=unknown_review_failed&reason={_quote(str(err), safe='')}",
            status_code=303,
        )
    flash = (
        "unknown_not_on_exchange"
        if result.get("outcome") == "not_on_exchange"
        else "unknown_reviewed"
    )
    return RedirectResponse(f"/system/unknown?flash={flash}", status_code=303)


@router.get("/system/transitions", response_class=HTMLResponse, response_model=None)
def system_transitions(request: Request) -> Any:
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    try:
        page_num = int(request.query_params.get("page") or "1")
    except ValueError:
        page_num = 1
    entity = (request.query_params.get("entity") or "all").strip().lower()
    conn = db_conn_for_cfg(cfg, data_dir)
    try:
        storage.init_schema(conn)
        data = transitions_page(conn, entity=entity, page=page_num)
    finally:
        conn.close()
    return _system_template(request, "system/transitions.html", **data)


@router.get("/system/audit", response_class=HTMLResponse, response_model=None)
def system_audit(request: Request) -> Any:
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    raw_cat = (request.query_params.get("filter") or "").strip().lower()
    category = raw_cat if raw_cat in CATEGORIES else None
    try:
        raw_page = int(request.query_params.get("page") or "1")
    except ValueError:
        raw_page = 1
    conn = db_conn_for_cfg(cfg, data_dir)
    from signalpilot.gui.pagination import build_pager_context, page_bounds

    try:
        rows, total = list_operator_audit(
            conn, category=category, page=raw_page, page_size=PAGE_SIZE
        )
        page, pages, _ = page_bounds(page=raw_page, page_size=PAGE_SIZE, total=total)
        if page != raw_page:
            rows, total = list_operator_audit(
                conn, category=category, page=page, page_size=PAGE_SIZE
            )
    finally:
        conn.close()
    filt = category or "all"
    pager = build_pager_context(
        base_path="/system/audit",
        page=page,
        page_size=PAGE_SIZE,
        total=total,
        query={"filter": filt} if filt != "all" else {},
        prev_key="audit_page_prev",
        next_key="audit_page_next",
    )
    return _system_template(
        request,
        "system/audit.html",
        rows=rows,
        audit_total=total,
        audit_page=page,
        audit_pages=pages,
        audit_filter=filt,
        audit_categories=CATEGORIES,
        audit_page_size=PAGE_SIZE,
        **pager,
    )


def _updates_htmx(request: Request) -> bool:
    return (request.headers.get("HX-Request") or "").lower() == "true"


def _update_response(request: Request, *, do_fetch: bool) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    root: Path = request.app.state.root
    snap = check_for_updates(root, app_version=__version__, do_fetch=do_fetch)
    return templates.TemplateResponse(
        request,
        "partials/overview_updates.html",
        _ctx(request, update=snap),
    )


def _updates_post_response(request: Request, *, do_fetch: bool) -> Any:
    body = _update_response(request, do_fetch=do_fetch)
    if isinstance(body, RedirectResponse):
        return body
    if _updates_htmx(request):
        return body
    return RedirectResponse("/system/updates", status_code=303)


@router.get("/partials/tickers", response_class=HTMLResponse, response_model=None)
def tickers_partial(request: Request) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    return templates.TemplateResponse(
        request,
        "partials/header_tickers.html",
        _ctx(request, header_tickers=fetch_header_tickers()),
    )


@router.get("/partials/positions-live-pnl", response_class=HTMLResponse, response_model=None)
def positions_live_pnl_partial(request: Request) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    lang = _lang(request)
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    dash = '<span class="muted" title="{title}">—</span>'
    if cfg.mode != Mode.live:
        title = html.escape(t("upnl_unavailable_paper", lang))
        body = dash.format(title=title)
        return HTMLResponse(
            body + '<span id="upnl-total" hx-swap-oob="true" class="muted">—</span>'
        )

    now = time.monotonic()
    cache: dict[str, Any] = getattr(request.app.state, "positions_live_cache", {})
    cache_key = f"{cfg.exchange.name}:{cfg.exchange.market_type}"
    hit = cache.get(cache_key)
    venue_by_sym: dict[str, dict[str, Any]] | None = None
    fetch_err: str | None = None
    if hit and now - hit[0] < 10.0:
        venue_by_sym = hit[1]
        fetch_err = hit[2]
    else:
        load_env_file(request.app.state.env_path)
        adapter: Any = None
        try:
            secrets = load_secrets(require_mtb=False)
            adapter = create_adapter(cfg, secrets)
            adapter.connect()
            venue_by_sym = venue_positions_by_display(adapter)
        except Exception as exc:  # noqa: BLE001
            fetch_err = f"{type(exc).__name__}: {exc}"
            venue_by_sym = None
        finally:
            if adapter is not None:
                try:
                    adapter.close()
                except Exception:  # noqa: BLE001
                    pass
        cache[cache_key] = (now, venue_by_sym, fetch_err)
        request.app.state.positions_live_cache = cache

    conn = db_conn_for_cfg(cfg, data_dir)
    try:
        positions = storage.list_open_positions(conn)
    finally:
        conn.close()

    if fetch_err or venue_by_sym is None:
        title = html.escape(t("upnl_unavailable_error", lang))
        parts = [dash.format(title=title)]
        parts.append(
            '<span id="upnl-total" hx-swap-oob="true" class="muted" title="' + title + '">—</span>'
        )
        return HTMLResponse("".join(parts))

    total = 0.0
    parts: list[str] = []
    for p in positions:
        sid = html.escape(str(p.get("signal_id") or ""))
        sym = str(p.get("symbol") or "")
        row = venue_by_sym.get(sym)
        if not row:
            parts.append(
                f'<span id="upnl-{sid}" hx-swap-oob="true" class="muted" title="'
                f'{html.escape(t("upnl_unavailable_error", lang))}">—</span>'
            )
            continue
        upnl = float(row.get("unrealisedPnl") or row.get("unrealizedPnl") or 0.0)
        total += upnl
        mark = float(row.get("markPrice") or 0.0)
        css = "pnl-pos" if upnl >= 0 else "pnl-neg"
        sign = "+" if upnl >= 0 else "−"
        val = f"{sign}{abs(upnl):.4f} USDT"
        mark_html = (
            f' <small class="muted tabular-nums" dir="ltr">@ {mark:.6g}</small>' if mark > 0 else ""
        )
        parts.append(
            f'<span id="upnl-{sid}" hx-swap-oob="true" class="pnl-pill {css}" dir="ltr">'
            f"{html.escape(val)}{mark_html}</span>"
        )
    t_css = "pnl-pos" if total >= 0 else "pnl-neg"
    t_sign = "+" if total >= 0 else "−"
    parts.append(
        f'<span id="upnl-total" hx-swap-oob="true" class="tabular-nums {t_css}" dir="ltr">'
        f"{t_sign}{abs(total):.4f} USDT</span>"
    )
    return HTMLResponse("".join(parts))


@router.get("/partials/session-pnl", response_class=HTMLResponse, response_model=None)
def session_pnl_partial(request: Request) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    conn = db_conn_for_cfg(cfg, data_dir)
    try:
        view = build_performance_view(conn, cfg=cfg)
    finally:
        conn.close()
    return templates.TemplateResponse(
        request,
        "partials/session_pnl_chart.html",
        _ctx(request, perf_view=view),
    )


@router.get("/system/telegram", response_class=HTMLResponse, response_model=None)
def system_telegram(request: Request) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    state = build_telegram_page_state(
        cfg=cfg,
        env_path=request.app.state.env_path,
        data_dir=data_dir,
    )
    return _system_template(request, "system/telegram.html", telegram=state)


@router.post("/system/telegram/save")
def system_telegram_save(
    request: Request,
    csrf_token: str | None = Form(None),
    bot_token: str = Form(""),
    chat_id: str = Form(""),
    enabled: str | None = Form(None),
    telegram_on: str | None = Form(None),
    reporting_on: str | None = Form(None),
    digest_hour: str = Form("8"),
    poll_seconds: str = Form("2"),
) -> RedirectResponse:
    denied = _need_auth(request)
    if denied:
        return denied
    bad = _check_csrf(request, csrf_token)
    if bad:
        return bad
    token_clean = (bot_token or "").strip()
    if token_clean and not validate_telegram_token(token_clean):
        return RedirectResponse("/system/telegram?error=telegram_token", status_code=303)
    admin_id = validate_chat_id(chat_id)
    if admin_id is None:
        return RedirectResponse("/system/telegram?error=telegram_chat", status_code=303)
    digest = validate_digest_hour(digest_hour)
    poll = validate_poll_seconds(poll_seconds)
    if digest is None or poll is None:
        return RedirectResponse("/system/telegram?error=telegram_settings", status_code=303)
    _, config_path, data_dir = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    try:
        merged = merge_telegram_notifications(
            cfg,
            enabled=enabled is not None,
            telegram=telegram_on is not None,
            telegram_reporting=reporting_on is not None,
            telegram_chat_id=admin_id,
            telegram_digest_hour=digest,
            telegram_poll_seconds=poll,
        )
    except Exception:
        logger.exception("Invalid Telegram notification settings")
        return RedirectResponse("/system/telegram?error=telegram_settings", status_code=303)
    failed = _save_config_or_redirect(merged, config_path, error_target="/system/telegram")
    if failed:
        return failed
    load_env_file(request.app.state.env_path)
    save_telegram_token_from_form(
        bot_token=token_clean or None, env_path=request.app.state.env_path
    )
    load_env_file(request.app.state.env_path, override=True)
    svc = getattr(request.app.state, "telegram_operator", None)
    if svc is not None:
        svc.reload()
    _audit_event(
        request, action="config_change", category="changes", detail="telegram settings saved"
    )
    return RedirectResponse("/system/telegram?flash=telegram_saved", status_code=303)


@router.post("/system/telegram/test")
def system_telegram_test(
    request: Request,
    csrf_token: str | None = Form(None),
) -> RedirectResponse:
    denied = _need_auth(request)
    if denied:
        return denied
    bad = _check_csrf(request, csrf_token)
    if bad:
        return bad
    svc = getattr(request.app.state, "telegram_operator", None)
    if svc is None or not svc.send_test_report():
        return RedirectResponse("/system/telegram?error=telegram_test", status_code=303)
    return RedirectResponse("/system/telegram?flash=telegram_test", status_code=303)


@router.get("/system/updates", response_class=HTMLResponse, response_model=None)
def system_updates(request: Request) -> Any:
    root: Path = request.app.state.root
    snap = check_for_updates(root, app_version=__version__, do_fetch=False)
    return _system_template(request, "system/updates.html", update=snap)


@router.get("/partials/updates", response_class=HTMLResponse, response_model=None)
def updates_partial(request: Request) -> Any:
    return _update_response(request, do_fetch=True)


@router.post("/system/updates/check", response_class=HTMLResponse, response_model=None)
def updates_check(request: Request, csrf_token: str | None = Form(None)) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    bad = _check_csrf(request, csrf_token)
    if bad:
        return bad
    return _updates_post_response(request, do_fetch=True)


@router.post("/system/updates/apply", response_class=HTMLResponse, response_model=None)
def updates_apply(
    request: Request,
    csrf_token: str | None = Form(None),
    confirm: str = Form(""),
) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    bad = _check_csrf(request, csrf_token)
    if bad:
        return bad
    if confirm.strip() != UPDATE_APPLY_PHRASE:
        return RedirectResponse("/system/updates?error=updates_confirm", status_code=303)
    root: Path = request.app.state.root
    snap = apply_fast_forward(root, app_version=__version__)
    if not _updates_htmx(request):
        return RedirectResponse("/system/updates", status_code=303)
    return templates.TemplateResponse(
        request,
        "partials/overview_updates.html",
        _ctx(request, update=snap),
    )


def _register_post_only_form_get_handlers() -> None:
    """Expose GET aliases so CSRF redirects and typed URLs are HTML, not JSON 405."""
    for path in POST_ONLY_FORM_TARGETS:
        if path == "/logout":
            continue
        name = "get_" + path.strip("/").replace("/", "_")
        router.add_api_route(
            path,
            redirect_post_only_form_get,
            methods=["GET"],
            include_in_schema=False,
            name=name,
        )


_register_post_only_form_get_handlers()


__all__ = [
    "POST_ONLY_FORM_TARGETS",
    "TEMPLATES_DIR",
    "redirect_post_only_form_get",
    "router",
    "safe_get_for_post_form",
]
