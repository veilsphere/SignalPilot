"""Telegram remote control: reports, confirmed actions, strict allowlist."""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from signalpilot.notify.telegram_reports import (
    cap_telegram_message,
    format_operator_health_html,
    format_operator_positions_html,
    format_operator_status_html,
    format_welcome_html,
)

logger = logging.getLogger(__name__)

CONFIRM_TTL_SEC = 30.0
RATE_LIMIT_PER_MIN = 24
CALLBACK_CONFIRM_PREFIX = "sp:confirm:"
CALLBACK_CANCEL = "sp:cancel"
CALLBACK_PANEL_PREFIX = "sp:panel:"
CALLBACK_LANG_PREFIX = "sp:lang:"
CALLBACK_CLOSE_ASK_PREFIX = "sp:closeask:"
CMD_WORKER_START = "/worker_start"

SENSITIVE_COMMANDS = frozenset(
    {"/emergency", "/pause", "/resume", CMD_WORKER_START, "/stop", "/stop_all"}
)
PUBLIC_COMMANDS = frozenset(
    {
        "/start",
        "/menu",
        "/home",
        "/status",
        "/positions",
        "/health",
        "/pause",
        "/resume",
        CMD_WORKER_START,
        "/stop",
        "/emergency",
        "/stop_all",
        "/close",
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
    CMD_WORKER_START: "_do_start",
    "/stop": "_do_stop",
    "/emergency": "_do_emergency",
    "/stop_all": "_do_stop_all",
}

_PANEL_ACTIONS = frozenset(
    {
        "status",
        "report",
        "digest",
        "positions",
        "health",
        "help",
        "pause",
        "resume",
        "stop",
        "emergency",
        "stop_all",
        "worker_start",
        "language",
        "home",
        "close",
    }
)

_PANEL_ICONS = {
    "telegram_panel_status": "📊",
    "telegram_panel_report": "📋",
    "telegram_panel_positions": "📌",
    "telegram_panel_health": "💚",
    "telegram_panel_language": "🌐",
    "telegram_panel_help": "❓",
    "telegram_panel_pause": "⏸️",
    "telegram_panel_resume": "▶️",
    "telegram_panel_worker_start": "🟢",
    "telegram_panel_stop": "⏹️",
    "telegram_panel_emergency": "🚨",
    "telegram_panel_stop_all": "🛑",
    "telegram_panel_home": "🏠",
    "telegram_reply_menu": "🏠",
}

_CONFIRM_ICONS = {
    "telegram_confirm_pause": "⏸️",
    "telegram_confirm_resume": "▶️",
    "telegram_confirm_start": "🟢",
    "telegram_confirm_stop": "⏹️",
    "telegram_emergency_confirm": "🚨",
    "telegram_confirm_close": "📤",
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
        data_dir: Path | str | None = None,
        use_outbox: bool = True,
    ) -> None:
        self.token = token
        self.allowed_chat_ids = set(allowed_chat_ids or [])
        self._risk_reject_seen: set[tuple[str, str, str, str]] = set()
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
        self._pending_confirm: dict[int, dict[str, Any]] = {}
        self._close_asks: dict[str, dict[str, Any]] = {}
        self._chat_lang: dict[int, str] = dict(chat_languages or {})
        self._data_dir: Path | None = Path(data_dir) if data_dir is not None else None
        self._rate: dict[int, list[float]] = {}
        self._outbox = None
        if use_outbox and token and data_dir is not None:
            from signalpilot.notify.telegram_outbox import TelegramOutbox, outbox_db_path

            self._outbox = TelegramOutbox(outbox_db_path(Path(data_dir)))
            self._outbox.set_notifier(self)

    def start_outbox_sender(self) -> None:
        if self._outbox is not None:
            self._outbox.start_sender(self)

    def _audit_operator(self, *, verb: str, chat_id: int, kind: str = "command") -> None:
        """Record a Telegram operator action. Never logs tokens or raw update URLs."""
        verb = (verb or "").split()[0].strip()
        if not verb:
            return
        try:
            from signalpilot.operator_audit import append_operator_audit
            from signalpilot.storage import db as storage

            conn = None
            close = False
            ctl = self.execution_control
            manager = getattr(ctl, "_manager", None) if ctl is not None else None
            if manager is not None and getattr(manager, "conn", None) is not None:
                conn = manager.conn
            else:
                cfg = getattr(ctl, "_cfg", None)
                db_path = getattr(cfg, "db_path", None) if cfg is not None else None
                if db_path is not None:
                    conn = storage.connect(db_path)
                    close = True
            if conn is None:
                return
            try:
                append_operator_audit(
                    conn,
                    action="telegram_command",
                    category="telegram",
                    actor=f"chat:{int(chat_id)}",
                    source="telegram",
                    detail=f"{kind} {verb}",
                )
            finally:
                if close:
                    conn.close()
        except Exception:  # noqa: BLE001
            logger.exception("telegram audit failed")

    def render_risk_rejection_for_chat(
        self,
        snapshot: dict[str, Any],
        *,
        chat_id: int,
        account: str = "",
        signal_version: object = "",
        dashboard_base: str = "",
    ) -> str | None:
        from signalpilot.notify.templates import (
            render_risk_rejection,
            risk_rejection_dedupe_key,
        )

        audience = "private" if int(chat_id) > 0 else "public"
        key = risk_rejection_dedupe_key(
            account=account or str(chat_id),
            signal_id=str(snapshot.get("signal_id") or ""),
            signal_version=signal_version or snapshot.get("policy_version") or "",
            decision=str(snapshot.get("reason") or snapshot.get("outcome") or ""),
        )
        if key in self._risk_reject_seen:
            return None
        self._risk_reject_seen.add(key)
        lang = "fa" if audience == "private" else self._lang(chat_id)
        return render_risk_rejection(
            snapshot,
            audience=audience,
            lang=lang,
            dashboard_base=dashboard_base,
        )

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

    def _confirm_keyboard(self, token: str, chat_id: int) -> dict[str, Any]:
        confirm = self._tr(chat_id, "telegram_btn_confirm")
        cancel = self._tr(chat_id, "telegram_btn_cancel")
        return {
            "inline_keyboard": [
                [
                    {"text": f"✅ {confirm}", "callback_data": f"{CALLBACK_CONFIRM_PREFIX}{token}"},
                    {"text": f"❌ {cancel}", "callback_data": CALLBACK_CANCEL},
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
        coalesce_key: str | None = None,
        dedupe_key: str | None = None,
    ) -> bool:
        if not self._client or not self.token:
            return False
        if not self.is_allowed(chat_id):
            return False
        lang = self._lang(chat_id)
        text = cap_telegram_message(message, lang)
        if self._outbox is not None:
            return self._outbox.enqueue(
                chat_id,
                text,
                reply_markup=reply_markup,
                dedupe_key=dedupe_key,
                coalesce_key=coalesce_key,
                allow_dedupe=level != "CRITICAL",
            )
        return bool(
            self._deliver_send_message(
                chat_id=chat_id,
                text=text,
                parse_mode="HTML",
                reply_markup=reply_markup,
            ).get("ok")
        )

    def _deliver_send_message(
        self,
        *,
        chat_id: int,
        text: str,
        parse_mode: str | None = "HTML",
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """HTTP POST /sendMessage (outbox sender and direct-send fallback)."""
        if not self._client:
            return {"ok": False, "error": "no_client"}
        body: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if parse_mode:
            body["parse_mode"] = parse_mode
        if reply_markup:
            body["reply_markup"] = reply_markup
        try:
            resp = self._client.post("/sendMessage", json=body)
        except httpx.HTTPError as exc:
            logger.warning("telegram send failed: %s", exc)
            return {"ok": False, "error": str(exc)}
        if resp.status_code < 300:
            return {"ok": True, "status_code": resp.status_code}
        retry_after = 0.0
        err_text = resp.text[:400]
        if resp.status_code == 429:
            try:
                data = resp.json()
                retry_after = float(data.get("parameters", {}).get("retry_after") or 0)
            except (json.JSONDecodeError, TypeError, ValueError):
                retry_after = 0.0
            if retry_after <= 0:
                raw = resp.headers.get("Retry-After")
                try:
                    retry_after = float(raw) if raw else 1.0
                except ValueError:
                    retry_after = 1.0
        try:
            data = resp.json()
            desc = str(data.get("description") or err_text)
        except json.JSONDecodeError:
            desc = err_text
        return {
            "ok": False,
            "status_code": resp.status_code,
            "error": desc,
            "retry_after": retry_after,
        }

    def send_response(self, response: CommandResponse, *, chat_id: int) -> bool:
        return self.send(response.text, chat_id=chat_id, reply_markup=response.reply_markup)

    def _ctx(self) -> dict[str, Any]:
        if self.context_provider:
            return self.context_provider()
        return {}

    def _lang(self, chat_id: int) -> str:
        if self._data_dir is not None:
            from signalpilot.notify.telegram_lang import resolve_chat_language

            return resolve_chat_language(self._data_dir, chat_id)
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
        raw = data or ""
        if raw.startswith(CALLBACK_CONFIRM_PREFIX):
            verb = "callback:confirm"
        elif raw.startswith(CALLBACK_LANG_PREFIX):
            verb = "callback:language"
        else:
            # Panel ids only — never log a token-bearing payload.
            verb = raw.split(":")[0:3]
            verb = ":".join(verb)[:80]
        if verb:
            self._audit_operator(verb=verb, chat_id=chat_id, kind="callback")
        if data == CALLBACK_CANCEL:
            self._pending_confirm.pop(chat_id, None)
            return CommandResponse(
                self._with_icon(chat_id, "telegram_confirm_cancelled", "❌"),
                reply_markup=self._admin_panel_keyboard(chat_id),
            )
        if data.startswith(CALLBACK_LANG_PREFIX):
            code = data[len(CALLBACK_LANG_PREFIX) :].lower().split("-", 1)[0]
            from signalpilot.gui.i18n import SUPPORTED_LOCALES

            if code not in SUPPORTED_LOCALES:
                return CommandResponse(self._tr(chat_id, "telegram_language_usage"))
            self._chat_lang[chat_id] = code
            if self._lang_persist:
                self._lang_persist(chat_id, code)
            text = self._tr(chat_id, "telegram_language_set").format(lang=code)
            return CommandResponse(text, reply_markup=self._admin_panel_keyboard(chat_id))
        if data.startswith(CALLBACK_PANEL_PREFIX):
            action = data[len(CALLBACK_PANEL_PREFIX) :]
            if action not in _PANEL_ACTIONS:
                return CommandResponse("")
            return self._panel_action(action, chat_id)
        if data.startswith(CALLBACK_CLOSE_ASK_PREFIX):
            token = data[len(CALLBACK_CLOSE_ASK_PREFIX) :]
            return self._begin_close_confirm(chat_id, ask_token=token)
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
        verb = ((text or "").strip().split() or [""])[0].lower()
        if verb and verb != "/confirm":
            self._audit_operator(verb=verb, chat_id=chat_id, kind="command")
        if not self._rate_ok(chat_id):
            return CommandResponse(self._tr(chat_id, "telegram_rate_limited"))
        parts = (text or "").strip().split()
        cmd = parts[0].lower() if parts else ""
        if cmd not in PUBLIC_COMMANDS:
            return CommandResponse(self._tr(chat_id, "telegram_unknown_cmd"))
        if cmd in ("/start", "/menu", "/home"):
            return self._welcome_panel(chat_id)
        if cmd == CMD_WORKER_START and self._live_start_blocked():
            return CommandResponse(self._with_icon(chat_id, "telegram_live_start_refused", "⚡"))
        if cmd in SENSITIVE_COMMANDS:
            tok = self.issue_confirm_token(chat_id, cmd)
            key = {
                "/pause": "telegram_confirm_pause",
                "/resume": "telegram_confirm_resume",
                CMD_WORKER_START: "telegram_confirm_start",
                "/stop": "telegram_confirm_stop",
                "/emergency": "telegram_emergency_confirm",
                "/stop_all": "telegram_confirm_stop_all",
            }[cmd]
            msg = self._tr(chat_id, key)
            icon = _CONFIRM_ICONS.get(key)
            if icon and not msg.startswith(icon):
                msg = f"{icon} {msg}"
            if "{token}" in msg or "{seconds}" in msg:
                msg = msg.format(token=tok, seconds=int(CONFIRM_TTL_SEC))
            return CommandResponse(msg, reply_markup=self._confirm_keyboard(tok, chat_id))
        if cmd == "/confirm":
            if len(parts) < 2:
                return CommandResponse(self._tr(chat_id, "telegram_confirm_usage"))
            pending_cmd = self.consume_confirm(chat_id, parts[1])
            if not pending_cmd:
                return CommandResponse(self._tr(chat_id, "telegram_confirm_invalid"))
            self._audit_operator(verb=str(pending_cmd), chat_id=chat_id, kind="confirm")
            return self._execute_confirmed(pending_cmd, chat_id)
        if cmd == "/help":
            return CommandResponse(self._tr(chat_id, "telegram_help_text"))
        if cmd == "/language":
            if len(parts) < 2:
                return CommandResponse(
                    self._tr(chat_id, "telegram_language_usage"),
                    reply_markup=self._language_picker_keyboard(),
                )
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
        lang = self._lang(chat_id)
        if cmd == "/status":
            return CommandResponse(format_operator_status_html(ctx, lang))
        if cmd == "/positions":
            return self._positions_response(chat_id, ctx)
        if cmd == "/close":
            target = parts[1].strip() if len(parts) > 1 else ""
            if target:
                return self._begin_close_confirm(chat_id, signal_id=target)
            return self._positions_response(chat_id, ctx, for_close=True)
        if cmd == "/health":
            return CommandResponse(format_operator_health_html(ctx, lang))
        return CommandResponse("ok")

    def _mode_is_live(self) -> bool:
        mode = str(self._ctx().get("mode", "paper")).lower()
        return mode == "live"

    def _live_start_blocked(self) -> bool:
        """Block initiating LIVE when the dashboard/CLI arm file is missing."""
        if not self._mode_is_live():
            return False
        ctl = self.execution_control
        if ctl is not None and hasattr(ctl, "live_start_blocked"):
            return bool(ctl.live_start_blocked())
        ctx = self._ctx()
        if "live_armed" in ctx:
            return not bool(ctx.get("live_armed"))
        return True

    def _result_with_status(self, chat_id: int, key: str, icon: str) -> CommandResponse:
        lang = self._lang(chat_id)
        text = self._with_icon(chat_id, key, icon)
        snap = format_operator_status_html(self._ctx(), lang)
        return CommandResponse(
            f"{text}\n\n{snap}",
            reply_markup=self._admin_panel_keyboard(chat_id),
        )

    def _welcome_panel(self, chat_id: int) -> CommandResponse:
        ctx = self._ctx()
        extra = self._status_extra() if self._status_extra else {}
        reporting_on = bool(extra.get("reporting_enabled"))
        short = format_welcome_html(ctx, self._lang(chat_id), reporting_enabled=reporting_on)
        markup = self._admin_panel_keyboard(chat_id)
        menu_row = [
            self._panel_button(chat_id, "telegram_reply_menu", "home"),
        ]
        markup["inline_keyboard"].append(menu_row)
        return CommandResponse(short, reply_markup=markup)

    def _panel_button(self, chat_id: int, key: str, action: str) -> dict[str, str]:
        icon = _PANEL_ICONS.get(key, "")
        label = self._tr(chat_id, key)
        text = f"{icon} {label}".strip() if icon else label
        return {"text": text, "callback_data": f"{CALLBACK_PANEL_PREFIX}{action}"}

    def _admin_panel_keyboard(self, chat_id: int) -> dict[str, Any]:
        def btn(key, action):
            return self._panel_button(chat_id, key, action)

        return {
            "inline_keyboard": [
                [btn("telegram_panel_status", "status"), btn("telegram_panel_report", "report")],
                [
                    btn("telegram_panel_positions", "positions"),
                    btn("telegram_panel_health", "health"),
                ],
                [btn("telegram_panel_language", "language"), btn("telegram_panel_help", "help")],
                [btn("telegram_panel_pause", "pause"), btn("telegram_panel_resume", "resume")],
                [
                    btn("telegram_panel_worker_start", "worker_start"),
                    btn("telegram_panel_stop", "stop"),
                ],
                [
                    btn("telegram_panel_emergency", "emergency"),
                    btn("telegram_panel_stop_all", "stop_all"),
                ],
                [btn("telegram_panel_home", "home")],
            ]
        }

    def _language_picker_keyboard(self) -> dict[str, Any]:
        from signalpilot.gui.i18n import LANG_NATIVE, SUPPORTED_LOCALES

        rows: list[list[dict[str, str]]] = []
        row: list[dict[str, str]] = []
        for code in SUPPORTED_LOCALES:
            label = LANG_NATIVE.get(code, code)
            row.append({"text": label, "callback_data": f"{CALLBACK_LANG_PREFIX}{code}"})
            if len(row) == 3:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        return {"inline_keyboard": rows}

    def _panel_action(self, action: str, chat_id: int) -> CommandResponse:
        if action == "language":
            return CommandResponse(
                self._tr(chat_id, "telegram_language_usage"),
                reply_markup=self._language_picker_keyboard(),
            )
        if action == "home":
            return self._welcome_panel(chat_id)
        if action == "worker_start" and self._live_start_blocked():
            return CommandResponse(self._with_icon(chat_id, "telegram_live_start_refused", "⚡"))
        cmd_map = {
            "status": "/status",
            "report": "/report",
            "digest": "/digest",
            "positions": "/positions",
            "close": "/close",
            "health": "/health",
            "help": "/help",
            "pause": "/pause",
            "resume": "/resume",
            "stop": "/stop",
            "emergency": "/emergency",
            "stop_all": "/stop_all",
            "worker_start": CMD_WORKER_START,
        }
        mapped = cmd_map.get(action)
        if not mapped:
            return CommandResponse("")
        return self.handle_command(mapped, chat_id=chat_id)

    def _execute_confirmed(self, cmd: str, chat_id: int) -> CommandResponse:
        if cmd.startswith("close:"):
            return self._do_close(chat_id, cmd[6:])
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
        return CommandResponse(
            self._with_icon(chat_id, "telegram_paused", "⏸️"),
            reply_markup=self._admin_panel_keyboard(chat_id),
        )

    def _do_resume(self, chat_id: int) -> CommandResponse:
        if self.execution_control is None:
            return CommandResponse(self._tr(chat_id, "telegram_resume_unavailable"))
        ok = False
        if hasattr(self.execution_control, "resume_entries"):
            ok = self.execution_control.resume_entries()
        elif hasattr(self.execution_control, "resume"):
            ok = bool(self.execution_control.resume())
        if ok:
            return CommandResponse(
                self._with_icon(chat_id, "telegram_resumed", "▶️"),
                reply_markup=self._admin_panel_keyboard(chat_id),
            )
        return CommandResponse(self._tr(chat_id, "telegram_resume_blocked"))

    def _do_start(self, chat_id: int) -> CommandResponse:
        if self.execution_control is None:
            return CommandResponse(self._tr(chat_id, "telegram_start_unavailable"))
        if hasattr(self.execution_control, "start_worker"):
            ok, reason = self.execution_control.start_worker()
            if reason == "live_refused":
                return CommandResponse(
                    self._with_icon(chat_id, "telegram_live_start_refused", "⚡")
                )
            if ok:
                return self._result_with_status(chat_id, "telegram_started", "🟢")
            fail = self._with_icon(chat_id, "telegram_start_failed", "⚠️")
            snap = format_operator_status_html(self._ctx(), self._lang(chat_id))
            return CommandResponse(f"{fail}\n\n{snap}")
        return CommandResponse(self._tr(chat_id, "telegram_start_unavailable"))

    def _do_stop(self, chat_id: int) -> CommandResponse:
        if self.execution_control is None:
            return CommandResponse(self._tr(chat_id, "telegram_stop_unavailable"))
        if hasattr(self.execution_control, "stop_worker"):
            if self.execution_control.stop_worker():
                return self._result_with_status(chat_id, "telegram_stopped", "⏹️")
            fail = self._with_icon(chat_id, "telegram_stop_failed", "⚠️")
            snap = format_operator_status_html(self._ctx(), self._lang(chat_id))
            return CommandResponse(f"{fail}\n\n{snap}")
        return CommandResponse(self._tr(chat_id, "telegram_stop_unavailable"))

    def _do_emergency(self, chat_id: int) -> CommandResponse:
        if self.execution_control is None:
            return CommandResponse(self._tr(chat_id, "telegram_emergency_noop"))
        if self.execution_control.apply_emergency_l2():
            return CommandResponse(
                self._with_icon(chat_id, "telegram_emergency_applied", "🚨"),
                reply_markup=self._admin_panel_keyboard(chat_id),
            )
        return CommandResponse(self._tr(chat_id, "telegram_emergency_noop"))

    def _do_stop_all(self, chat_id: int) -> CommandResponse:
        from signalpilot.notify.telegram_reports import _h

        ctl = self.execution_control
        if ctl is None or not hasattr(ctl, "stop_all"):
            return CommandResponse(self._tr(chat_id, "telegram_stop_all_unavailable"))
        result = ctl.stop_all(actor=f"chat:{int(chat_id)}", source="telegram")
        closed = result.get("closed") or []
        failed = result.get("failed") or []
        if result.get("halted"):
            text = self._tr(chat_id, "telegram_stop_all_ok").format(
                closed=_h(len(closed)),
                failed=_h(len(failed)),
            )
            if not text.startswith("🛑"):
                text = f"🛑 {text}"
            return CommandResponse(text, reply_markup=self._admin_panel_keyboard(chat_id))
        return CommandResponse(
            self._tr(chat_id, "telegram_stop_all_failed"),
            reply_markup=self._admin_panel_keyboard(chat_id),
        )

    def _with_icon(self, chat_id: int, key: str, icon: str) -> str:
        msg = self._tr(chat_id, key)
        if icon and not msg.startswith(icon):
            return f"{icon} {msg}"
        return msg

    def _tr(self, chat_id: int, key: str) -> str:
        from signalpilot.gui.i18n import t

        return t(key, self._lang(chat_id))

    def _positions_response(
        self, chat_id: int, ctx: dict[str, Any] | None = None, *, for_close: bool = False
    ) -> CommandResponse:
        snapshot = ctx if ctx is not None else self._ctx()
        lang = self._lang(chat_id)
        text = format_operator_positions_html(snapshot, lang)
        if for_close:
            text = text + "\n" + self._tr(chat_id, "telegram_close_pick")
        return CommandResponse(text, reply_markup=self._positions_close_keyboard(snapshot, chat_id))

    def _positions_close_keyboard(self, ctx: dict[str, Any], chat_id: int) -> dict[str, Any]:
        from signalpilot.notify.telegram_reports import _h

        rows: list[list[dict[str, str]]] = []
        label = self._tr(chat_id, "telegram_btn_close")
        now = time.monotonic()
        # Drop expired ask tokens.
        self._close_asks = {
            tok: meta
            for tok, meta in self._close_asks.items()
            if float(meta.get("expires") or 0) > now
        }
        positions = list(ctx.get("positions") or [])
        for pos in positions[:20]:
            sid = str(pos.get("signal_id") or "").strip()
            if not sid:
                continue
            token = hashlib.sha256(f"{chat_id}:{sid}:{now}".encode()).hexdigest()[:8]
            self._close_asks[token] = {
                "signal_id": sid,
                "expires": now + 300.0,
            }
            symbol = str(pos.get("symbol") or sid)
            side = str(pos.get("side") or "")
            caption = f"📤 {label} {_h(symbol)}"
            if side:
                caption = f"{caption} {side}"
            # Callback data must stay short; label is display-only.
            rows.append(
                [{"text": caption[:64], "callback_data": f"{CALLBACK_CLOSE_ASK_PREFIX}{token}"}]
            )
        rows.append(
            [
                {
                    "text": f"🏠 {self._tr(chat_id, 'telegram_panel_home')}",
                    "callback_data": f"{CALLBACK_PANEL_PREFIX}home",
                }
            ]
        )
        return {"inline_keyboard": rows}

    def _begin_close_confirm(
        self, chat_id: int, *, signal_id: str | None = None, ask_token: str | None = None
    ) -> CommandResponse:
        from signalpilot.notify.telegram_reports import _h

        sid = (signal_id or "").strip()
        if ask_token:
            meta = self._close_asks.get(ask_token)
            if not meta or time.monotonic() > float(meta.get("expires") or 0):
                return CommandResponse(self._tr(chat_id, "telegram_confirm_invalid"))
            sid = str(meta.get("signal_id") or "").strip()
        if not sid:
            return CommandResponse(self._tr(chat_id, "telegram_close_missing"))
        ctx = self._ctx()
        match = None
        for pos in ctx.get("positions") or []:
            if str(pos.get("signal_id") or "") == sid:
                match = pos
                break
        if match is None:
            return CommandResponse(self._tr(chat_id, "telegram_close_missing"))
        tok = self.issue_confirm_token(chat_id, f"close:{sid}")
        symbol = _h(match.get("symbol") or sid)
        side = _h(match.get("side") or "—")
        msg = self._tr(chat_id, "telegram_confirm_close").format(
            symbol=symbol,
            side=side,
            signal_id=_h(sid),
            seconds=int(CONFIRM_TTL_SEC),
            token=tok,
        )
        if not msg.startswith("📤"):
            msg = f"📤 {msg}"
        return CommandResponse(msg, reply_markup=self._confirm_keyboard(tok, chat_id))

    def _do_close(self, chat_id: int, signal_id: str) -> CommandResponse:
        from signalpilot.notify.telegram_reports import _h

        sid = (signal_id or "").strip()
        if not sid:
            return CommandResponse(self._tr(chat_id, "telegram_close_missing"))
        ctl = self.execution_control
        if ctl is None or not hasattr(ctl, "close_signal"):
            return CommandResponse(self._tr(chat_id, "telegram_close_unavailable"))
        result = ctl.close_signal(sid, actor=f"chat:{int(chat_id)}", source="telegram")
        if result.get("ok"):
            text = self._tr(chat_id, "telegram_close_ok").format(signal_id=_h(sid))
            if not text.startswith("📤"):
                text = f"📤 {text}"
            return CommandResponse(text, reply_markup=self._admin_panel_keyboard(chat_id))
        reason = _h(result.get("reason") or "close_failed")
        if str(result.get("reason") or "") in {"not_found", "already_closed", "missing_signal_id"}:
            return CommandResponse(self._tr(chat_id, "telegram_close_missing"))
        text = self._tr(chat_id, "telegram_close_failed").format(signal_id=_h(sid), reason=reason)
        return CommandResponse(text, reply_markup=self._admin_panel_keyboard(chat_id))
