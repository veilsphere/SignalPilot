"""Telegram remote control: read-mostly, L1 pause, L2 with timed confirm."""

from __future__ import annotations

import hashlib
import logging
import time
from typing import Any, Callable

import httpx

logger = logging.getLogger(__name__)

CONFIRM_TTL_SEC = 30.0
SENSITIVE_COMMANDS = frozenset({"/emergency"})
PUBLIC_COMMANDS = frozenset(
    {
        "/status",
        "/positions",
        "/health",
        "/pause",
        "/resume",
        "/emergency",
        "/confirm",
        "/language",
        "/help",
    }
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
        self._pending_confirm: dict[int, dict[str, Any]] = {}
        self._chat_lang: dict[int, str] = {}

    def is_allowed(self, chat_id: int) -> bool:
        if chat_id <= 0:
            return False
        return not self.allowed_chat_ids or chat_id in self.allowed_chat_ids

    def issue_confirm_token(self, chat_id: int, cmd: str) -> str:
        token = hashlib.sha256(f"{chat_id}{time.time()}".encode()).hexdigest()[:8]
        self._pending_confirm[chat_id] = {
            "cmd": cmd,
            "token": token,
            "expires": time.monotonic() + CONFIRM_TTL_SEC,
        }
        return token

    def confirm_sensitive(self, chat_id: int, token: str) -> bool:
        """Validate token without consuming (tests / legacy)."""
        pending = self._pending_confirm.get(chat_id)
        if not pending:
            return False
        if time.monotonic() > float(pending["expires"]):
            return False
        return pending["token"] == token

    def consume_confirm(self, chat_id: int, token: str) -> str:
        pending = self._pending_confirm.get(chat_id)
        if not pending:
            return ""
        if time.monotonic() > float(pending["expires"]):
            self._pending_confirm.pop(chat_id, None)
            return ""
        if pending["token"] != token:
            return ""
        self._pending_confirm.pop(chat_id, None)
        return str(pending.get("cmd") or "")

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

    def _lang(self, chat_id: int) -> str:
        return self._chat_lang.get(chat_id, "en")

    def handle_command(self, text: str, *, chat_id: int) -> str:
        if not self.is_allowed(chat_id):
            return "chat not allowed"
        parts = (text or "").strip().split()
        cmd = parts[0].lower() if parts else ""
        if cmd not in PUBLIC_COMMANDS:
            return self._tr(chat_id, "telegram_unknown_cmd")
        if cmd in SENSITIVE_COMMANDS:
            tok = self.issue_confirm_token(chat_id, cmd)
            return self._tr(chat_id, "telegram_emergency_confirm").format(
                token=tok, seconds=int(CONFIRM_TTL_SEC)
            )
        if cmd == "/confirm":
            if len(parts) < 2:
                return self._tr(chat_id, "telegram_confirm_invalid")
            pending = self.consume_confirm(chat_id, parts[1])
            if pending == "/emergency" and self.execution_control is not None:
                if self.execution_control.apply_emergency_l2():
                    return self._tr(chat_id, "telegram_emergency_applied")
                return self._tr(chat_id, "telegram_emergency_noop")
            return self._tr(chat_id, "telegram_confirm_invalid")
        if cmd == "/help":
            return self._tr(chat_id, "telegram_help_text")
        if cmd == "/language":
            if len(parts) < 2:
                return self._tr(chat_id, "telegram_language_usage")
            code = parts[1].lower().split("-", 1)[0]
            if code not in ("en", "fa"):
                return self._tr(chat_id, "telegram_language_usage")
            self._chat_lang[chat_id] = code
            return self._tr(chat_id, "telegram_language_set").format(lang=code)

        ctx = self._ctx()
        if cmd == "/status":
            return self._tr(chat_id, "telegram_status_line").format(
                mode=ctx.get("mode", "paper"),
                state=ctx.get("state", "unknown"),
                emergency=ctx.get("emergency_level", 0),
            )
        if cmd == "/positions":
            return self._tr(chat_id, "telegram_positions_line").format(
                n=ctx.get("open_positions", 0),
            )
        if cmd == "/health":
            return self._tr(chat_id, "telegram_health_line").format(
                regime=ctx.get("regime", "NORMAL"),
                reconciled=ctx.get("reconciled", True),
                killed=ctx.get("killed", False),
            )
        if cmd == "/pause":
            if self.execution_control is not None:
                self.execution_control.pause()
                return self._tr(chat_id, "telegram_paused")
            return self._tr(chat_id, "telegram_pause_unavailable")
        if cmd == "/resume":
            if self.execution_control is not None:
                if self.execution_control.resume():
                    return self._tr(chat_id, "telegram_resumed")
                return self._tr(chat_id, "telegram_resume_blocked")
            return self._tr(chat_id, "telegram_resume_unavailable")
        return "ok"

    def _tr(self, chat_id: int, key: str) -> str:
        from signalpilot.gui.i18n import t

        return t(key, self._lang(chat_id))