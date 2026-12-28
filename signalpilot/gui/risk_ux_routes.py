"""Dashboard routes for risk UX, timeline, and redacted export."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from signalpilot.gui.botctl import BotController
from signalpilot.gui.configio import load_app_config
from signalpilot.gui.operator_context import operator_glance
from signalpilot.gui.risk_ux import (
    header_indicators,
    redacted_risk_export,
    risk_breakdown,
    risk_editor_state,
    risk_first_screen,
    signal_timeline,
    validate_risk_payload,
    why_rejected,
)
from signalpilot.storage import db as storage

router = APIRouter()


def _need_auth(request: Request) -> RedirectResponse | JSONResponse | None:
    from signalpilot.gui.auth import is_authenticated

    if is_authenticated(request, auth_required=bool(request.app.state.auth_required)):
        return None
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": "auth"}, status_code=401)
    return RedirectResponse("/login?error=auth", status_code=303)


def _cfg(request: Request):
    path = request.app.state.config_path
    return load_app_config(path if path.is_file() else None)


def _conn(cfg):
    assert cfg.db_path is not None
    conn = storage.connect(cfg.db_path)
    storage.init_schema(conn)
    return conn


def _ctx(request: Request, **extra: Any) -> dict[str, Any]:
    from signalpilot.gui.routes import _ctx as base_ctx

    return base_ctx(request, **extra)


@router.get("/api/risk/export")
def api_risk_export(request: Request) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    cfg = _cfg(request)
    bot = BotController(request.app.state.data_dir).status()
    conn = _conn(cfg)
    try:
        risk = storage.load_risk_state(conn)
        glance = operator_glance(conn, cfg=cfg, bot=bot, killed=risk.killed)
        payload = redacted_risk_export(conn, cfg=cfg, glance=glance, balance=None, bot=bot)
    finally:
        conn.close()
    return JSONResponse(payload)


@router.get("/api/risk/breakdown")
def api_risk_breakdown(request: Request) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    cfg = _cfg(request)
    conn = _conn(cfg)
    try:
        rows = risk_breakdown(conn)
    finally:
        conn.close()
    return JSONResponse({"rows": rows})


@router.get("/api/signals/timeline")
def api_signal_timeline(
    request: Request,
    symbol: str | None = None,
    mode: str | None = None,
    reason: str | None = None,
    status: str | None = None,
    since: str | None = None,
    until: str | None = None,
) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    cfg = _cfg(request)
    conn = _conn(cfg)
    try:
        rows = signal_timeline(
            conn, symbol=symbol, mode=mode, reason=reason, status=status, since=since, until=until
        )
    finally:
        conn.close()
    return JSONResponse(
        {
            "rows": rows,
            "steps": [
                "received",
                "validated",
                "sized",
                "reserved",
                "sent",
                "filled",
                "protected",
                "closed",
            ],
        }
    )


@router.get("/api/signals/{signal_id}/why-rejected")
def api_why_rejected(request: Request, signal_id: str) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    cfg = _cfg(request)
    conn = _conn(cfg)
    try:
        snap = why_rejected(conn, signal_id)
    finally:
        conn.close()
    if snap is None:
        return JSONResponse({"detail": "not_found"}, status_code=404)
    return JSONResponse(snap)


@router.get("/system/signals/timeline", response_class=HTMLResponse, response_model=None)
def timeline_page(request: Request) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    from signalpilot.gui.routes import templates

    cfg = _cfg(request)
    bot = BotController(request.app.state.data_dir).status()
    conn = _conn(cfg)
    try:
        risk = storage.load_risk_state(conn)
        glance = operator_glance(conn, cfg=cfg, bot=bot, killed=risk.killed)
        rows = signal_timeline(
            conn,
            symbol=request.query_params.get("symbol"),
            mode=request.query_params.get("mode"),
            reason=request.query_params.get("reason"),
            status=request.query_params.get("status"),
            since=request.query_params.get("since"),
            until=request.query_params.get("until"),
        )
        header = header_indicators(cfg=cfg, bot=bot, glance=glance, conn=conn)
        first = risk_first_screen(conn, cfg=cfg, glance=glance, balance=None)
    finally:
        conn.close()
    return templates.TemplateResponse(
        request,
        "timeline.html",
        _ctx(
            request,
            cfg=cfg,
            glance=glance,
            header_indicators=header,
            risk_screen=first,
            timeline_rows=rows,
            filters={
                "symbol": request.query_params.get("symbol") or "",
                "mode": request.query_params.get("mode") or "",
                "reason": request.query_params.get("reason") or "",
                "status": request.query_params.get("status") or "",
                "since": request.query_params.get("since") or "",
                "until": request.query_params.get("until") or "",
            },
        ),
    )


@router.get("/system/signals/{signal_id}/why", response_class=HTMLResponse, response_model=None)
def why_page(request: Request, signal_id: str) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    from signalpilot.gui.routes import templates

    cfg = _cfg(request)
    conn = _conn(cfg)
    try:
        snap = why_rejected(conn, signal_id)
    finally:
        conn.close()
    return templates.TemplateResponse(
        request,
        "why_rejected.html",
        _ctx(request, cfg=cfg, snapshot=snap, signal_id=signal_id),
    )


@router.post("/risk/preview")
def risk_preview(
    request: Request,
    csrf_token: str = Form(...),
    risk_pct: float = Form(...),
    leverage: int = Form(...),
    margin_mode: str = Form("isolated"),
    max_concurrent_positions: int = Form(5),
    max_positions_per_symbol: int = Form(1),
    max_portfolio_risk_pct: float = Form(...),
    daily_loss_limit_pct: float = Form(3.0),
    weekly_loss_limit_pct: float = Form(5.0),
    max_drawdown_pct: float = Form(10.0),
    on_daily_limit: str = Form("stop_new"),
) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    from signalpilot.gui.auth import validate_csrf
    from signalpilot.gui.routes import templates

    if not validate_csrf(request, csrf_token):
        return RedirectResponse("/risk?error=csrf", status_code=303)
    err = validate_risk_payload(
        {
            "risk_pct": risk_pct,
            "leverage": leverage,
            "max_portfolio_risk_pct": max_portfolio_risk_pct,
        }
    )
    cfg = _cfg(request)
    state = risk_editor_state(cfg)
    state["preview_requested"] = {
        "risk_pct": risk_pct,
        "leverage": leverage,
        "margin_mode": margin_mode,
        "max_concurrent_positions": max_concurrent_positions,
        "max_positions_per_symbol": max_positions_per_symbol,
        "max_portfolio_risk_pct": max_portfolio_risk_pct,
        "daily_loss_limit_pct": daily_loss_limit_pct,
        "weekly_loss_limit_pct": weekly_loss_limit_pct,
        "max_drawdown_pct": max_drawdown_pct,
        "on_daily_limit": on_daily_limit,
        "error": err,
    }
    from signalpilot.risk.safe_defaults import risk_guards_panel

    return templates.TemplateResponse(
        request,
        "risk.html",
        _ctx(
            request,
            cfg=cfg,
            ui_view="pro",
            risk_guards=risk_guards_panel(cfg),
            risk_editor=state,
            preview_only=True,
        ),
    )
