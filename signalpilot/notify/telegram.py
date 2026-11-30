"""Telegram control plane: allowlist, dedup alerts, sensitive confirm tokens."""

from __future__ import annotations

import hashlib
import logging
import time
from typing import Any, Callable

import httpx

logger = logging.getLogger(__name__)

SENSITIVE_COMMANDS = frozenset({"/closeall", "/emergency", "/close"})
COMMANDS = (
    "/status",
    "/balance",
    "/positions",
    "/orders",
    "/pnl",
    "/risk",
    "/signals",
    "/health",
    "/pause",
    "/resume",
    "/close",
    "/closeall",
    "/emergency",
    "/report",
)


class TelegramNotifier:
    def __init__(
        self,
        *,
        token: str | None = None,
        allowed_chat_ids: list[int] | None = None,
        transport: httpx.BaseTransport | None = None,
        context_provider: Callable[[], dict[str, Any]] | None = None,
        execution_control: Any | None = None,
    ) -> None:
        self.token = token
        self.allowed_chat_ids = set(allowed_chat_ids or [])
        self.context_provider = context_provider
        self.execution_control = execution_control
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
        self._pending_sensitive: dict[int, str] = {}

    def is_allowed(self, chat_id: int) -> bool:
        return not self.allowed_chat_ids or chat_id in self.allowed_chat_ids

    def issue_confirm_token(self, chat_id: int) -> str:
        token = hashlib.sha256(f"{chat_id}{time.time()}".encode()).hexdigest()[:8]
        self._confirm_tokens[chat_id] = token
        return token

    def confirm_sensitive(self, chat_id: int, token: str) -> bool:
        return self._confirm_tokens.pop(chat_id, None) == token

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

    def _ctx(self) -> dict[str, Any]:
        if self.context_provider:
            return self.context_provider()
        return {}

    def handle_command(self, text: str, *, chat_id: int) -> str:
        parts = (text or "").strip().split()
        cmd = parts[0].lower() if parts else ""
        if cmd not in COMMANDS and cmd != "/confirm":
            return "Unknown command"
        if cmd in SENSITIVE_COMMANDS:
            tok = self.issue_confirm_token(chat_id)
            self._pending_sensitive[chat_id] = cmd
            return f"Send /confirm {tok} to run {cmd}"
        if cmd == "/confirm":
            if len(parts) < 2 or not self.confirm_sensitive(chat_id, parts[1]):
                return "Invalid confirm token"
            pending = self._pending_sensitive.pop(chat_id, "")
            if pending == "/emergency" and self.execution_control is not None:
                self.execution_control.apply_emergency_l2()
                return "emergency L2 applied"
            if pending == "/pause" and self.execution_control is not None:
                self.execution_control.pause()
                return "paused"
            if pending in ("/close", "/closeall"):
                return f"Confirmed: {pending} (use site close signals)"
            return f"Confirmed: {pending or 'ok'}"
        ctx = self._ctx()
        if cmd == "/status":
            return f"mode={ctx.get('mode', 'paper')} state={ctx.get('state', 'unknown')}"
        if cmd == "/balance":
            return f"balance_usdt={ctx.get('balance', 'n/a')}"
        if cmd == "/positions":
            return f"open_positions={ctx.get('open_positions', 0)}"
        if cmd == "/orders":
            return f"open_orders={ctx.get('open_orders', 0)}"
        if cmd == "/risk":
            return f"killed={ctx.get('killed', False)} emergency_L={ctx.get('emergency_level', 0)}"
        if cmd == "/health":
            return f"regime={ctx.get('regime', 'NORMAL')} reconciled={ctx.get('reconciled', True)}"
        if cmd == "/pause":
            if self.execution_control is not None:
                self.execution_control.pause()
                return "paused"
            return "pause unavailable (no execution control)"
        if cmd == "/resume":
            if self.execution_control is not None:
                if self.execution_control.resume():
                    return "resumed"
                return "resume blocked (kill switch or killed state)"
            return "resume unavailable (no execution control)"
        if cmd == "/report":
            return f"pnl_session={ctx.get('session_pnl', 0)}"
        if cmd in ("/pnl", "/signals", "/emergency"):
            return f"{cmd}: see dashboard /system/*"
        return "ok"