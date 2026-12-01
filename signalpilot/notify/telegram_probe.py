"""Honest Telegram Bot API probe (getMe only; fixed official host)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

_TELEGRAM_API = "https://api.telegram.org"


@dataclass(frozen=True)
class TelegramProbeResult:
    ok: bool
    username: str | None = None
    error: str | None = None


def probe_bot_token(token: str, *, transport: httpx.BaseTransport | None = None) -> TelegramProbeResult:
    if not token or ":" not in token:
        return TelegramProbeResult(ok=False, error="invalid_format")
    url = f"{_TELEGRAM_API}/bot{token}/getMe"
    try:
        with httpx.Client(transport=transport, timeout=12.0) as client:
            resp = client.get(url)
    except httpx.HTTPError as exc:
        return TelegramProbeResult(ok=False, error=str(exc))
    if resp.status_code >= 300:
        return TelegramProbeResult(ok=False, error=f"http_{resp.status_code}")
    try:
        data: dict[str, Any] = resp.json()
    except ValueError:
        return TelegramProbeResult(ok=False, error="bad_json")
    if not data.get("ok"):
        return TelegramProbeResult(ok=False, error="api_not_ok")
    result = data.get("result") or {}
    username = result.get("username")
    return TelegramProbeResult(ok=True, username=str(username) if username else None)