"""Authenticated, read-only, rate-limited Troubleshooting Center routes."""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from signalpilot.gui.botctl import BotController
from signalpilot.gui.configio import load_app_config
from signalpilot.gui.live_arm import is_live_armed
from signalpilot.gui.troubleshooting import build_troubleshooting_report
from signalpilot.storage import db as storage

router = APIRouter()

_RATE_LOCK = threading.Lock()
_RATE_BUCKETS: dict[str, deque[float]] = {}
_RATE_LIMIT = 30
_RATE_WINDOW_SEC = 60.0


def _check_rate_limit(key: str) -> tuple[bool, int]:
    now = time.monotonic()
    with _RATE_LOCK:
        bucket = _RATE_BUCKETS.setdefault(key, deque())
        while bucket and (now - bucket[0]) > _RATE_WINDOW_SEC:
            bucket.popleft()
        if len(bucket) >= _RATE_LIMIT:
            retry_after = max(1, int(_RATE_WINDOW_SEC - (now - bucket[0])))
            return False, retry_after
        bucket.append(now)
        return True, 0


def reset_troubleshooting_rate_limit() -> None:
    """Test helper to clear in-memory rate-limit buckets."""
    with _RATE_LOCK:
        _RATE_BUCKETS.clear()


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


def _run_report(request: Request) -> dict[str, Any]:
    cfg = _cfg(request)
    bot = BotController(request.app.state.data_dir).status()
    live_armed = is_live_armed(request.app.state.data_dir)
    conn = _conn(cfg)
    try:
        return build_troubleshooting_report(conn, cfg=cfg, bot=bot, live_armed=live_armed)
    finally:
        conn.close()


@router.get("/api/troubleshooting")
def api_troubleshooting(request: Request) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    client_host = request.client.host if request.client else "unknown"
    allowed, retry_after = _check_rate_limit(f"ts:{client_host}")
    if not allowed:
        return JSONResponse(
            {"detail": "rate_limited", "retry_after": retry_after},
            status_code=429,
            headers={"Retry-After": str(retry_after)},
        )
    report = _run_report(request)
    return JSONResponse(report, headers={"Cache-Control": "no-store"})


@router.get("/system/troubleshooting", response_class=HTMLResponse, response_model=None)
def page_troubleshooting(request: Request) -> Any:
    denied = _need_auth(request)
    if denied:
        return denied
    report = _run_report(request)
    from signalpilot.gui.routes import templates

    return templates.TemplateResponse(
        request,
        "system/troubleshooting.html",
        _ctx(request, ts_report=report),
    )
