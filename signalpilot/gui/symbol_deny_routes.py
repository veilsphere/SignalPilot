"""Dashboard add/remove routes for the operator symbol denylist."""

from __future__ import annotations

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse

from signalpilot.gui.configio import apply_symbol_deny_list, load_app_config
from signalpilot.gui.routes import (
    POST_ONLY_FORM_TARGETS,
    _audit_event,
    _check_csrf,
    _need_auth,
    _paths,
    _save_config_or_redirect,
    redirect_post_only_form_get,
)
from signalpilot.signals.symbol_denylist import add_symbols, remove_symbols

ADD_PATH = "/filters/symbol-deny/add"
REMOVE_PATH = "/filters/symbol-deny/remove"
SAFE_NEXT = frozenset({"/", "/filters"})

# GET on these paths must redirect to an HTML page, never JSON 405.
POST_ONLY_FORM_TARGETS[ADD_PATH] = "/filters"
POST_ONLY_FORM_TARGETS[REMOVE_PATH] = "/filters"

router = APIRouter()


def _safe_next(raw: str | None) -> str:
    path = (raw or "/filters").strip() or "/filters"
    path = path.split("?", 1)[0]
    if path in SAFE_NEXT:
        return path
    return "/filters"


@router.post(ADD_PATH)
def symbol_deny_add(
    request: Request,
    csrf_token: str = Form(...),
    symbols: str = Form(""),
    next: str = Form("/filters"),
) -> RedirectResponse:
    denied = _need_auth(request)
    if denied:
        return denied
    bad = _check_csrf(request, csrf_token)
    if bad:
        return bad
    target = _safe_next(next)
    _, config_path, _ = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    updated = add_symbols(cfg.signals.symbol_deny, symbols)
    added = [item for item in updated if item not in set(cfg.signals.symbol_deny)]
    cfg = apply_symbol_deny_list(cfg, updated)
    failed = _save_config_or_redirect(cfg, config_path, error_target=target)
    if failed:
        return failed
    detail = ", ".join(added) if added else "(none)"
    _audit_event(
        request,
        action="symbol_deny_add",
        category="changes",
        detail=detail,
    )
    return RedirectResponse(f"{target}?flash=saved", status_code=303)


@router.post(REMOVE_PATH)
def symbol_deny_remove(
    request: Request,
    csrf_token: str = Form(...),
    symbol: str = Form(""),
    next: str = Form("/filters"),
) -> RedirectResponse:
    denied = _need_auth(request)
    if denied:
        return denied
    bad = _check_csrf(request, csrf_token)
    if bad:
        return bad
    target = _safe_next(next)
    _, config_path, _ = _paths(request)
    cfg = load_app_config(config_path if config_path.is_file() else None)
    cfg = apply_symbol_deny_list(cfg, remove_symbols(cfg.signals.symbol_deny, symbol))
    failed = _save_config_or_redirect(cfg, config_path, error_target=target)
    if failed:
        return failed
    _audit_event(
        request,
        action="symbol_deny_remove",
        category="changes",
        detail=symbol.strip() or "(none)",
    )
    return RedirectResponse(f"{target}?flash=saved", status_code=303)


router.add_api_route(ADD_PATH, redirect_post_only_form_get, methods=["GET"])
router.add_api_route(REMOVE_PATH, redirect_post_only_form_get, methods=["GET"])
