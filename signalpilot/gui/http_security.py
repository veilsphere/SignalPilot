"""Trusted-proxy client IP, session Secure cookie, and HTTP security headers."""

from __future__ import annotations

import os
import re

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from signalpilot.gui.auth import is_loopback_host

_SESSION_COOKIE = "session"
_SET_COOKIE_RE = re.compile(rb"^set-cookie$", re.I)


def _parse_trusted_proxies() -> frozenset[str]:
    raw = os.environ.get("SIGNALPILOT_GUI_TRUSTED_PROXIES", "").strip()
    if not raw:
        return frozenset()
    return frozenset(p.strip() for p in raw.split(",") if p.strip())


def trusted_proxy_ips() -> frozenset[str]:
    return _parse_trusted_proxies()


def peer_ip(request: Request) -> str:
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def _forwarded_client_ip(request: Request) -> str | None:
    forwarded = request.headers.get("x-forwarded-for", "").strip()
    if forwarded:
        return forwarded.split(",", 1)[0].strip()
    real = request.headers.get("x-real-ip", "").strip()
    return real or None


def client_ip_from_request(request: Request) -> str:
    """Rate-limit key: direct peer IP unless the peer is a configured trusted proxy."""
    peer = peer_ip(request)
    if peer in trusted_proxy_ips():
        derived = _forwarded_client_ip(request)
        if derived:
            return derived
    return peer


def _forwarded_proto(request: Request) -> str:
    raw = request.headers.get("x-forwarded-proto", "").strip().lower()
    if raw:
        return raw.split(",", 1)[0].strip()
    return ""


def is_direct_loopback_http(request: Request) -> bool:
    """Browser-style plain HTTP to loopback (not TLS-terminated on a trusted local proxy)."""
    peer = peer_ip(request)
    if not is_loopback_host(peer):
        return False
    if request.url.scheme != "http":
        return False
    if peer in trusted_proxy_ips() and _forwarded_proto(request) == "https":
        return False
    return True


def session_cookie_secure(request: Request) -> bool:
    """Set the Secure flag only when the request is actually HTTPS.

    Plain HTTP — loopback or a public IP bind — never gets Secure, even if
    SIGNALPILOT_GUI_HTTPS is set. Trusted-proxy HTTPS (X-Forwarded-Proto) is
    honored only when the peer is in SIGNALPILOT_GUI_TRUSTED_PROXIES.
    """
    if request.url.scheme == "https":
        return True
    peer = peer_ip(request)
    if peer in trusted_proxy_ips() and _forwarded_proto(request) == "https":
        return True
    return False


def build_security_headers() -> dict[str, str]:
    csp = (
        "default-src 'self'; "
        "base-uri 'self'; "
        "form-action 'self'; "
        "frame-ancestors 'none'; "
        "object-src 'none'; "
        "img-src 'self' data:; "
        "font-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; "
        "connect-src 'self'"
    )
    return {
        "Content-Security-Policy": csp,
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "strict-origin-when-cross-origin",
        "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
    }


def _patch_set_cookie(headers: list[tuple[bytes, bytes]], add_secure: bool) -> None:
    if not add_secure:
        return
    for idx, (name, value) in enumerate(headers):
        if not _SET_COOKIE_RE.match(name):
            continue
        text = value.decode("latin-1")
        if not text.lower().startswith(f"{_SESSION_COOKIE}="):
            continue
        if "secure" in text.lower():
            continue
        headers[idx] = (name, (text + "; Secure").encode("latin-1"))


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        response = await call_next(request)
        for key, val in build_security_headers().items():
            if key not in response.headers:
                response.headers[key] = val
        return response


class SecureSessionCookieMiddleware:
    """ASGI middleware: add Secure to session Set-Cookie when appropriate."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope, receive)
        secure = session_cookie_secure(request)

        async def send_wrapper(message: Message) -> None:
            if secure and message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                _patch_set_cookie(headers, True)
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_wrapper)


__all__ = [
    "SecureSessionCookieMiddleware",
    "SecurityHeadersMiddleware",
    "build_security_headers",
    "client_ip_from_request",
    "peer_ip",
    "session_cookie_secure",
    "trusted_proxy_ips",
]