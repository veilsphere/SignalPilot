"""Dashboard login wall — public route allowlist and session gate."""

from __future__ import annotations

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from signalpilot.gui.auth import is_authenticated, password_is_set

_OPEN_EXACT = frozenset({"/healthz", "/login"})
_OPEN_PREFIXES = ("/static/", "/lang/", "/theme/")


def path_is_public(path: str) -> bool:
    if path in _OPEN_EXACT:
        return True
    return any(path.startswith(prefix) for prefix in _OPEN_PREFIXES)


def login_redirect_target(request: Request) -> str:
    if not password_is_set(request.app.state.data_dir):
        return "/login"
    if request.url.path.startswith("/api/"):
        return "/login?error=auth"
    return "/login?error=auth"


class LoginGuardMiddleware(BaseHTTPMiddleware):
    """Require a logged-in session for all routes except the public allowlist."""

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        path = request.url.path
        if path_is_public(path):
            if not (path.startswith("/lang/") and request.method != "GET"):
                return await call_next(request)
        if path == "/login" and request.method == "POST":
            return await call_next(request)
        data_dir = request.app.state.data_dir
        auth_required = bool(getattr(request.app.state, "auth_required", True))
        if not password_is_set(data_dir):
            if path == "/login":
                return await call_next(request)
            return RedirectResponse("/login", status_code=303)
        if is_authenticated(request, auth_required=auth_required):
            return await call_next(request)
        return RedirectResponse(login_redirect_target(request), status_code=303)


__all__ = ["LoginGuardMiddleware", "path_is_public"]