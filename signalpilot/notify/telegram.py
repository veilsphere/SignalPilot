"""Telegram remote control: reports, confirmed actions, strict allowlist."""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass
from typing import Any, Callable

import httpx

logger = logging.getLogger(__name__)

CONFIRM_TTL_SEC = 30.0
RATE_LIMIT_PER_MIN = 24
CALLBACK_CONFIRM_PREFIX = "sp:confirm:"
CALLBACK_CANCEL = "sp:cancel"

SENSITIVE_COMMANDS = frozenset({"/emergency", "/pause", "/resume", "/start", "/stop"})
PUBLIC_COMMANDS = frozenset(
    {
        "/status",
        "/positions",
        "/health",
        "/pause",
        "/resume",
        "/start",
        "/stop",
        "/emergency",
        "/confirm",
        "/report",
        "/digest",
        "/language",
        "/help",
    }
)

_PENDING_COMMAND_MAP = {
    "/pause": "_do_pause",
    "/resume": "_do_resume",
    "/start": "_do_start",
    "/stop": "_do_stop",
    "/emergency": "_do_emergency",
}


@dataclass(frozen=True)
class CommandResponse:
    text: str
    reply_markup: dict[str, Any] | None = None


class TelegramNotifier:
    def __init__(
        self,
        *,
        token: str | None = None,
        allowed_chat_ids: list[int] | None = None,
        transport: httpx.BaseTransport | None = None,
        context_provider: Callable[[], dict[str, Any]] | None = None,
        execution_control: Any | None = None,
        chat_languages: dict[int, str] | None = None,
        lang_persist: Callable[[int, str], None] | None = None,
        report_provider: Callable[[str], str] | None = None,
        digest_provider: Callable[[str], str] | None = None,
        status_extra: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.token = token
        self.allowed_chat_ids = set(allowed_chat_ids or [])
        self.context_provider = context_provider
        self.execution_control = execution_control
        self._lang_persist = lang_persist
        self._report_provider = report_provider
        self._digest_provider = digest_provider
        self._status_extra = status_extra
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
        self._chat_lang: dict[int, str] = dict(chat_languages or {})
        self._rate: dict[int, list[float]] = {}

    def is_allowed(self, chat_id: int) -> bool:
        if chat_id <= 0:
            return False
        if not self.allowed_chat_ids:
            return False
        return chat_id in self.allowed_chat_ids

    def issue_confirm_token(self, chat_id: int, cmd: str) -> str:
        token = hashlib.sha256(f"{chat_id}{time.time()}".encode()).hexdigest()[:8]
        self._pending_confirm[chat_id] = {
            "cmd": cmd,
            "token": token,
            "expires": time.monotonic() + CONFIRM_TTL_SEC,
        }
        return token

    def confirm_sensitive(self, chat_id: int, token: str) -> bool:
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

    def _confirm_keyboard(self, token: str) -> dict[str, Any]:
        return {
            "inline_keyboard": [
                [
                    {"text": "✓", "callback_data": f"{CALLBACK_CONFIRM_PREFIX}{token}"},
                    {"text": "✗", "callback_data": CALLBACK_CANCEL},
                ]
            ]
        }

    def _rate_ok(self, chat_id: int) -> bool:
        now = time.monotonic()
        hits = self._rate.setdefault(chat_id, [])
        hits[:] = [t for t in hits if now - t < 60.0]
        if len(hits) >= RATE_LIMIT_PER_MIN:
            return False
        hits.append(now)
        return True

    def send(
        self,
        message: str,
        *,
        chat_id: int,
        level: str = "INFO",
        reply_markup: dict[str, Any] | None = None,
    ) -> bool:
        if not self._client or not self.token:
            return False
        if not self.is_allowed(chat_id):
            return False
        if level != "CRITICAL":
            key = hashlib.sha256(message.encode()).hexdigest()[:16]
            now = time.monotonic()
            last = self._dedup.get(key, 0.0)
            if now - last < 60.0 and not reply_markup:
                return False
            self._dedup[key] = now
        body: dict[str, Any] = {"chat_id": chat_id, "text": message[:4000]}
        if reply_markup:
            body["reply_markup"] = reply_markup
        try:
            resp = self._client.post("/sendMessage", json=body)
            return resp.status_code < 300
        except httpx.HTTPError as exc:
            logger.warning("telegram send failed: %s", exc)
            return False

    def send_response(self, response: CommandResponse, *, chat_id: int) -> bool:
        return self.send(response.text, chat_id=chat_id, reply_markup=response.reply_markup)

    def _ctx(self) -> dict[str, Any]:
        if self.context_provider:
            return self.context_provider()
        return {}

    def _lang(self, chat_id: int) -> str:
        return self._chat_lang.get(chat_id, "en")

    def build_report_text(self, chat_id: int) -> str:
        if self._report_provider:
            text = self._report_provider(self._lang(chat_id)).strip()
            if text:
                return text
        return self._tr(chat_id, "telegram_report_empty")

    def build_digest_text(self, chat_id: int) -> str:
        if self._digest_provider:
            text = self._digest_provider(self._lang(chat_id)).strip()
            if text:
                return text
        return self._tr(chat_id, "telegram_report_empty")

    def handle_callback(self, data: str, *, chat_id: int) -> CommandResponse:
        if not self.is_allowed(chat_id):
            return CommandResponse("")
        if not self._rate_ok(chat_id):
            return CommandResponse(self._tr(chat_id, "telegram_rate_limited"))
        if data == CALLBACK_CANCEL:
            self._pending_confirm.pop(chat_id, None)
            return CommandResponse(self._tr(chat_id, "telegram_confirm_cancelled"))
        if not data.startswith(CALLBACK_CONFIRM_PREFIX):
            return CommandResponse("")
        token = data[len(CALLBACK_CONFIRM_PREFIX) :]
        if len(token) != 8 or not token.isalnum():
            return CommandResponse("")
        cmd = self.consume_confirm(chat_id, token)
        if not cmd:
            return CommandResponse(self._tr(chat_id, "telegram_confirm_invalid"))
        return self._execute_confirmed(cmd, chat_id)

    def handle_command(self, text: str, *, chat_id: int) -> CommandResponse:
        if not self.is_allowed(chat_id):
            return CommandResponse("")
        if not self._rate_ok(chat_id):
            return CommandResponse(self._tr(chat_id, "telegram_rate_limited"))
        parts = (text or "").strip().split()
        cmd = parts[0].lower() if parts else ""
        if cmd not in PUBLIC_COMMANDS:
            return CommandResponse(self._tr(chat_id, "telegram_unknown_cmd"))
        if cmd in SENSITIVE_COMMANDS:
            tok = self.issue_confirm_token(chat_id, cmd)
            key = {
                "/pause": "telegram_confirm_pause",
                "/resume": "telegram_confirm_resume",
                "/start": "telegram_confirm_start",
                "/stop": "telegram_confirm_stop",
                "/emergency": "telegram_emergency_confirm",
            }[cmd]
            msg = self._tr(chat_id, key)
            if "{token}" in msg or "{seconds}" in msg:
                msg = msg.format(token=tok, seconds=int(CONFIRM_TTL_SEC))
            return CommandResponse(msg, reply_markup=self._confirm_keyboard(tok))
        if cmd == "/confirm":
            if len(parts) < 2:
                return CommandResponse(self._tr(chat_id, "telegram_confirm_invalid"))
            pending_cmd = self.consume_confirm(chat_id, parts[1])
            if not pending_cmd:
                return CommandResponse(self._tr(chat_id, "telegram_confirm_invalid"))
            return self._execute_confirmed(pending_cmd, chat_id)
        if cmd == "/help":
            return CommandResponse(self._tr(chat_id, "telegram_help_text"))
        if cmd == "/language":
            if len(parts) < 2:
                return CommandResponse(self._tr(chat_id, "telegram_language_usage"))
            code = parts[1].lower().split("-", 1)[0]
            from signalpilot.gui.i18n import SUPPORTED_LOCALES

            if code not in SUPPORTED_LOCALES:
                return CommandResponse(self._tr(chat_id, "telegram_language_usage"))
            self._chat_lang[chat_id] = code
            if self._lang_persist:
                self._lang_persist(chat_id, code)
            return CommandResponse(self._tr(chat_id, "telegram_language_set").format(lang=code))
        if cmd == "/report":
            return CommandResponse(self.build_report_text(chat_id))
        if cmd == "/digest":
            return CommandResponse(self.build_digest_text(chat_id))

        ctx = self._ctx()
        if cmd == "/status":
            extra = self._status_extra() if self._status_extra else {}
            return CommandResponse(
                self._tr(chat_id, "telegram_status_line").format(
                    mode=ctx.get("mode", "paper"),
                    state=ctx.get("state", "unknown"),
                    emergency=ctx.get("emergency_level", 0),
                    bot="on" if ctx.get("bot_running") else "off",
                    positions=ctx.get("open_positions", 0),
                    reporting="on" if extra.get("reporting_enabled") else "off",
                )
            )
        if cmd == "/positions":
            return CommandResponse(
                self._tr(chat_id, "telegram_positions_line").format(n=ctx.get("open_positions", 0))
            )
        if cmd == "/health":
            return CommandResponse(
                self._tr(chat_id, "telegram_health_line").format(
                    regime=ctx.get("regime", "NORMAL"),
                    reconciled=ctx.get("reconciled", True),
                    killed=ctx.get("killed", False),
                )
            )
        return CommandResponse("ok")

    def _execute_confirmed(self, cmd: str, chat_id: int) -> CommandResponse:
        method = _PENDING_COMMAND_MAP.get(cmd)
        if method:
            return getattr(self, method)(chat_id)
        return CommandResponse(self._tr(chat_id, "telegram_confirm_invalid"))

    def _do_pause(self, chat_id: int) -> CommandResponse:
        if self.execution_control is None:
            return CommandResponse(self._tr(chat_id, "telegram_pause_unavailable"))
        if hasattr(self.execution_control, "pause_entries"):
            self.execution_control.pause_entries()
        elif hasattr(self.execution_control, "pause"):
            self.execution_control.pause()
        else:
            return CommandResponse(self._tr(chat_id, "telegram_pause_unavailable"))
        return CommandResponse(self._tr(chat_id, "telegram_paused"))

    def _do_resume(self, chat_id: int) -> CommandResponse:
        if self.execution_control is None:
            return CommandResponse(self._tr(chat_id, "telegram_resume_unavailable"))
        ok = False
        if hasattr(self.execution_control, "resume_entries"):
            ok = self.execution_control.resume_entries()
        elif hasattr(self.execution_control, "resume"):
            ok = bool(self.execution_control.resume())
        if ok:
            return CommandResponse(self._tr(chat_id, "telegram_resumed"))
        return CommandResponse(self._tr(chat_id, "telegram_resume_blocked"))

    def _do_start(self, chat_id: int) -> CommandResponse:
        if self.execution_control is None:
            return CommandResponse(self._tr(chat_id, "telegram_start_unavailable"))
        if hasattr(self.execution_control, "start_worker"):
            ok, reason = self.execution_control.start_worker()
            if reason == "live_refused":
                return CommandResponse(self._tr(chat_id, "telegram_live_start_refused"))
            if ok:
                return CommandResponse(self._tr(chat_id, "telegram_started"))
            return CommandResponse(self._tr(chat_id, "telegram_start_failed"))
        return CommandResponse(self._tr(chat_id, "telegram_start_unavailable"))

    def _do_stop(self, chat_id: int) -> CommandResponse:
        if self.execution_control is None:
            return CommandResponse(self._tr(chat_id, "telegram_stop_unavailable"))
        if hasattr(self.execution_control, "stop_worker"):
            if self.execution_control.stop_worker():
                return CommandResponse(self._tr(chat_id, "telegram_stopped"))
            return CommandResponse(self._tr(chat_id, "telegram_stop_failed"))
        return CommandResponse(self._tr(chat_id, "telegram_stop_unavailable"))

    def _do_emergency(self, chat_id: int) -> CommandResponse:
        if self.execution_control is None:
            return CommandResponse(self._tr(chat_id, "telegram_emergency_noop"))
        if self.execution_control.apply_emergency_l2():
            return CommandResponse(self._tr(chat_id, "telegram_emergency_applied"))
        return CommandResponse(self._tr(chat_id, "telegram_emergency_noop"))

    def _tr(self, chat_id: int, key: str) -> str:
        from signalpilot.gui.i18n import t

        return t(key, self._lang(chat_id))