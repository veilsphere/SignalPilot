"""FastAPI application factory and GUI entrypoint."""

from __future__ import annotations

import logging
import os
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware
from starlette.responses import JSONResponse, RedirectResponse, Response

from signalpilot.analytics.api import router as analytics_router
from signalpilot.envfile import load_env_file
from signalpilot.gui.auth import ensure_session_secret, load_login_failures, require_auth_for_bind
from signalpilot.gui.configio import default_config_path, load_app_config
from signalpilot.gui.http_security import SecureSessionCookieMiddleware, SecurityHeadersMiddleware
from signalpilot.gui.i18n import (
    DEFAULT_LANG,
    LANG_COOKIE,
    THEME_COOKIE,
    resolve_lang,
)
from signalpilot.gui.login_guard import LoginGuardMiddleware
from signalpilot.gui.risk_ux_routes import router as risk_ux_router
from signalpilot.gui.troubleshooting_routes import router as troubleshooting_router
from signalpilot.gui.routes import POST_ONLY_FORM_TARGETS, router, safe_get_for_post_form
from signalpilot.gui.symbol_deny_routes import router as symbol_deny_router
from signalpilot.logging_setup import setup_logging

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_app(
    *,
    host: str = "127.0.0.1",
    root: Path | None = None,
    config_path: Path | None = None,
    env_path: Path | None = None,
    data_dir: Path | None = None,
    default_lang: str = DEFAULT_LANG,
) -> FastAPI:
    """Build the dashboard app. Secrets never appear in responses."""
    setup_logging()
    root_path = (root or Path.cwd()).resolve()
    load_env_file(env_path if env_path is not None else root_path / ".env")

    cfg_path = (config_path or default_config_path(root_path)).resolve()
    cfg = load_app_config(cfg_path if cfg_path.is_file() else None)
    resolved_data = (data_dir or cfg.data_dir).resolve()
    resolved_data.mkdir(parents=True, exist_ok=True)

    auth_required = require_auth_for_bind(host)
    secret = ensure_session_secret(resolved_data)
    load_login_failures(resolved_data)

    app = FastAPI(title="SignalPilot", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(LoginGuardMiddleware)
    app.add_middleware(
        SessionMiddleware,
        secret_key=secret,
        same_site="lax",
        https_only=False,
        max_age=60 * 60 * 12,
    )
    app.add_middleware(SecureSessionCookieMiddleware)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    app.include_router(router)
    app.include_router(symbol_deny_router)
    app.include_router(risk_ux_router)
    app.include_router(troubleshooting_router)
    app.include_router(analytics_router)

    def _redirect_post_only_405(request: Request) -> RedirectResponse | None:
        path = request.url.path.rstrip("/") or "/"
        if path not in POST_ONLY_FORM_TARGETS:
            return None
        return RedirectResponse(
            safe_get_for_post_form(path, error=request.query_params.get("error")),
            status_code=303,
        )

    @app.exception_handler(StarletteHTTPException)
    async def _starlette_http_error(request: Request, exc: StarletteHTTPException) -> Response:
        if exc.status_code == 405:
            redirected = _redirect_post_only_405(request)
            if redirected is not None:
                return redirected
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)

    @app.exception_handler(HTTPException)
    async def _fastapi_http_error(request: Request, exc: HTTPException) -> Response:
        if exc.status_code == 405:
            redirected = _redirect_post_only_405(request)
            if redirected is not None:
                return redirected
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)

    app.state.host = host
    app.state.root = root_path
    app.state.config_path = cfg_path
    app.state.env_path = (env_path or (root_path / ".env")).resolve()
    app.state.data_dir = resolved_data
    app.state.auth_required = auth_required
    app.state.default_lang = default_lang
    app.state.probe_cache = {}
    app.state.positions_live_cache = {}
    app.state.telegram_operator = None
    app.state.pnl_sync_started = False

    def _audit_http(action: str, *, detail: str, category: str = "errors") -> None:
        try:
            from signalpilot.gui.configio import load_app_config as _load
            from signalpilot.gui.operator_context import db_conn_for_cfg
            from signalpilot.operator_audit import append_operator_audit

            cfg = _load(cfg_path if cfg_path.is_file() else None)
            conn = db_conn_for_cfg(cfg, resolved_data)
            try:
                append_operator_audit(
                    conn,
                    action=action,
                    category=category,
                    actor="system",
                    source="gui",
                    detail=detail,
                )
            finally:
                conn.close()
        except Exception:  # noqa: BLE001
            logger.exception("failed to write http audit")

    def _pnl_sync_loop() -> None:
        from signalpilot.analytics.exchange_pnl import sync_exchange_pnl
        from signalpilot.config import Mode
        from signalpilot.exchange.factory import create_adapter
        from signalpilot.gui.configio import load_app_config as _load_cfg
        from signalpilot.gui.operator_context import db_conn_for_cfg as _db
        from signalpilot.secrets import load_secrets

        while True:
            try:
                load_env_file((env_path or (root_path / ".env")).resolve())
                cfg = _load_cfg(cfg_path if cfg_path.is_file() else None)
                if (
                    cfg.mode != Mode.live
                    or cfg.exchange.name != "kucoin"
                    or cfg.exchange.market_type != "usdt_swap"
                ):
                    time.sleep(300)
                    continue
                secrets = load_secrets(require_mtb=False)
                adapter: Any = None
                conn = _db(cfg, resolved_data)
                try:
                    adapter = create_adapter(cfg, secrets)
                    adapter.connect()
                    sync_exchange_pnl(conn, adapter)
                finally:
                    if adapter is not None:
                        try:
                            adapter.close()
                        except Exception:  # noqa: BLE001
                            pass
                    conn.close()
            except Exception as exc:  # noqa: BLE001
                logger.warning("background exchange pnl sync: %s", exc)
            time.sleep(300)

    def _maybe_start_pnl_sync() -> None:
        if os.environ.get("SIGNALPILOT_DISABLE_PNL_SYNC") == "1":
            return
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return
        if getattr(app.state, "pnl_sync_started", False):
            return
        app.state.pnl_sync_started = True

        def _delayed_start() -> None:
            time.sleep(5)
            _pnl_sync_loop()

        threading.Thread(
            target=_delayed_start, name="exchange-pnl-sync", daemon=True
        ).start()

    @app.on_event("startup")
    def _telegram_operator_start() -> None:
        _audit_http("gui_start", detail=f"gui bound to {host}", category="system")
        _maybe_start_pnl_sync()
        from signalpilot.notify.telegram_operator import TelegramOperatorService

        svc = TelegramOperatorService(
            root=root_path,
            config_path=cfg_path,
            data_dir=resolved_data,
        )
        app.state.telegram_operator = svc
        try:
            svc.reload()
        except Exception as exc:  # noqa: BLE001
            logger.warning("telegram operator start failed: %s", exc)

    @app.on_event("shutdown")
    def _telegram_operator_stop() -> None:
        svc = getattr(app.state, "telegram_operator", None)
        if svc is not None:
            svc.shutdown()

    @app.exception_handler(Exception)
    async def _unhandled_error(request: Request, exc: Exception) -> Response:
        if isinstance(exc, (HTTPException, StarletteHTTPException)):
            if exc.status_code == 405:
                redirected = _redirect_post_only_405(request)
                if redirected is not None:
                    return redirected
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
        logger.exception("unhandled gui error path=%s", request.url.path)
        _audit_http(
            "app_error",
            detail=f"{request.method} {request.url.path} {type(exc).__name__}",
        )
        return JSONResponse({"detail": "internal_error"}, status_code=500)

    @app.middleware("http")
    async def ensure_lang_cookie(request: Request, call_next: Any) -> Response:
        response: Response = await call_next(request)
        path = request.url.path
        if (
            not path.startswith("/static")
            and not path.startswith("/favicon")
            and response.status_code >= 400
            and response.status_code not in {301, 302, 303, 304, 307, 308}
        ):
            _audit_http(
                "http_error",
                detail=f"{request.method} {path} -> {response.status_code}",
            )
        # /lang and /theme routes set cookies themselves — do not clobber.
        if LANG_COOKIE not in request.cookies and not path.startswith("/lang/"):
            lang = resolve_lang(
                cookie=None,
                accept_language=request.headers.get("accept-language"),
                default=str(request.app.state.default_lang),
            )
            response.set_cookie(
                LANG_COOKIE,
                lang,
                max_age=180 * 24 * 60 * 60,
                httponly=False,
                samesite="lax",
            )
        if THEME_COOKIE not in request.cookies and not path.startswith("/theme/"):
            response.set_cookie(
                THEME_COOKIE,
                "dark",
                max_age=180 * 24 * 60 * 60,
                httponly=False,
                samesite="lax",
            )
        return response

    logger.warning(
        "GUI bound to %s — dashboard login required. Set password on first visit or "
        "`signalpilot set-gui-password`. Prefer HTTPS or an SSH tunnel.",
        host,
    )

    return app


def run_gui(
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
    root: Path | None = None,
    config_path: Path | None = None,
    **kwargs: Any,
) -> None:
    """Serve the dashboard (blocking)."""
    import uvicorn

    app = create_app(host=host, root=root, config_path=config_path, **kwargs)
    url = f"http://127.0.0.1:{port}/" if host in ("0.0.0.0", "::") else f"http://{host}:{port}/"

    if open_browser and host in ("127.0.0.1", "localhost", "::1"):

        def _open() -> None:
            try:
                webbrowser.open(url)
            except Exception:  # noqa: BLE001
                pass

        threading.Timer(0.8, _open).start()

    logger.info("SignalPilot GUI at %s (paper default; no orders from Test connection)", url)
    uvicorn.run(app, host=host, port=port, log_level="info")
