"""Telegram notifier with allowlist and rate-limited alerts."""

from __future__ import annotations

import hashlib
import logging
import time
from typing import Any

import httpx

logger = logging.getLogger(__name__)

SENSITIVE_COMMANDS = frozenset({"/closeall", "/emergency", "/close"})


class TelegramNotifier:
    def __init__(
        self,
        *,
        token: str | None = None,
        allowed_chat_ids: list[int] | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.token = token
        self.allowed_chat_ids = set(allowed_chat_ids or [])
        self._client = (
            httpx.Client(
                base_url=f"https://api.telegram.org/bot{token}" if token else None,
                transport=transport,
                timeout=20.0,
            )
            if token
            else None
        )
        self._dedup: dict[str, float] = {}
        self._confirm_tokens: dict[int, str] = {}

    def is_allowed(self, chat_id: int) -> bool:
        return not self.allowed_chat_ids or chat_id in self.allowed_chat_ids

    def issue_confirm_token(self, chat_id: int) -> str:
        token = hashlib.sha256(f"{chat_id}{time.time()}".encode()).hexdigest()[:8]
        self._confirm_tokens[chat_id] = token
        return token

    def confirm_sensitive(self, chat_id: int, token: str) -> bool:
        return self._confirm_tokens.get(chat_id) == token

    def send(self, message: str, *, chat_id: int, level: str = "INFO") -> bool:
        if not self._client or not self.token:
            return False
        if not self.is_allowed(chat_id):
            logger.warning("telegram chat_id not allowed")
            return False
        if level != "CRITICAL":
            key = hashlib.sha256(message.encode()).hexdigest()[:16]
            now = time.monotonic()
            last = self._dedup.get(key, 0.0)
            if now - last < 60.0:
                return False
            self._dedup[key] = now
        try:
            resp = self._client.post(
                "/sendMessage",
                json={"chat_id": chat_id, "text": message[:4000]},
            )
            return resp.status_code < 300
        except httpx.HTTPError as exc:
            logger.warning("telegram send failed: %s", exc)
            return False

    def handle_command(self, text: str, *, chat_id: int) -> str:
        cmd = (text or "").strip().split()[0].lower() if text else ""
        if cmd in SENSITIVE_COMMANDS:
            token = self.issue_confirm_token(chat_id)
            return f"Confirm with token: {token}"
        if cmd == "/status":
            return "SignalPilot running (paper default)."
        return "Unknown command"