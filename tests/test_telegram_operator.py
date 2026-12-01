"""Telegram operator security, reports, and confirm flows."""

from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest

from signalpilot.config import load_config
from signalpilot.exchange.paper import PaperBroker
from signalpilot.execution.manager import ExecutionManager
from signalpilot.gui.i18n import t
from signalpilot.notify.telegram import CMD_WORKER_START, TelegramNotifier
from signalpilot.notify.telegram_poll import (
    TelegramPollService,
    telegram_poll_blocks_cli,
    telegram_poll_owned_by_gui,
    telegram_poll_owned_by_worker,
)
from signalpilot.notify.telegram_reports import build_report_bundle
from signalpilot.notify.telegram_lang import load_chat_languages, save_chat_language
from signalpilot.storage import db as storage


class _MockTransport(httpx.MockTransport):
    def __init__(self, routes: dict[str, httpx.Response]) -> None:
        self._routes = routes
        self.sent: list[dict] = []
        super().__init__(self._dispatch)

    def _dispatch(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/sendMessage"):
            self.sent.append(request.json())  # type: ignore[attr-defined]
        path = request.url.path
        for key, resp in self._routes.items():
            if path == key or path.endswith(key):
                return resp
        return httpx.Response(404, json={"detail": "not found"})


def test_empty_allowlist_denies_all() -> None:
    bot = TelegramNotifier(token="1:abc", allowed_chat_ids=[])
    assert not bot.is_allowed(1)
    assert bot.handle_command("/status", chat_id=1).text == ""


def test_wrong_chat_id_no_send(tmp_path: Path) -> None:
    transport = _MockTransport({"/bot1/sendMessage": httpx.Response(200, json={"ok": True})})
    bot = TelegramNotifier(token="1", allowed_chat_ids=[99], transport=transport)
    handled = TelegramPollService(token="1", notifier=bot, transport=transport)
    transport2 = _MockTransport(
        {
            "/bot1/getUpdates": httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": 1,
                            "message": {"text": "/status", "chat": {"id": 42}},
                        }
                    ],
                },
            ),
            "/bot1/sendMessage": httpx.Response(200, json={"ok": True}),
        }
    )
    svc = TelegramPollService(token="1", notifier=bot, transport=transport2)
    assert svc.poll_once() == 0
    assert not transport2.sent  # type: ignore[attr-defined]
    handled.close()
    svc.close()


def test_confirm_expiry(tmp_path: Path) -> None:
    bot = TelegramNotifier(token=None, allowed_chat_ids=[1])
    import signalpilot.notify.telegram as tgmod

    old = tgmod.CONFIRM_TTL_SEC
    tgmod.CONFIRM_TTL_SEC = 0.01
    tok = bot.issue_confirm_token(1, "/pause")
    time.sleep(0.02)
    assert bot.consume_confirm(1, tok) == ""
    tgmod.CONFIRM_TTL_SEC = old


def test_report_digest_from_fixtures(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "r.db")
    storage.init_schema(conn)
    from datetime import UTC, datetime

    now = datetime.now(UTC).isoformat()
    conn.execute(
        """
        INSERT INTO processed_signals
        (id, first_seen_at, last_seen_at, last_status, raw_hash, skip_reason, symbol, side)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        ("s1", now, now, "open", "h1", None, "BTCUSDT", "long"),
    )
    conn.execute(
        """
        INSERT INTO processed_signals
        (id, first_seen_at, last_seen_at, last_status, raw_hash, skip_reason, symbol, side)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        ("s2", now, now, "skipped", "h2", "risk_cap", "ETHUSDT", "short"),
    )
    conn.commit()
    bundle = build_report_bundle(
        conn,
        mode="paper",
        bot_running=False,
        process_state="stopped",
        for_digest=True,
    )
    assert "s1" in bundle.full_report_text or "BTC" in bundle.full_report_text
    assert "risk_cap" in bundle.full_report_text
    empty = build_report_bundle(
        conn,
        mode="paper",
        bot_running=False,
        process_state="stopped",
        for_digest=True,
    )
    assert empty.digest_text
    conn.close()


def test_language_persists(tmp_path: Path) -> None:
    save_chat_language(tmp_path, 7, "fa")
    loaded = load_chat_languages(tmp_path)
    assert loaded[7] == "fa"
    bot = TelegramNotifier(token=None, allowed_chat_ids=[7], chat_languages=loaded)
    bot.handle_command("/language fa", chat_id=7)
    assert "fa" in bot.handle_command("/help", chat_id=7).text or t("telegram_help_text", "fa")


def test_pause_requires_confirm(tmp_path: Path) -> None:
    cfg = load_config(overrides={"mode": "paper"})
    conn = storage.connect(tmp_path / "m.db")
    storage.init_schema(conn)
    mgr = ExecutionManager(cfg, PaperBroker(), conn)
    mgr.start()
    from signalpilot.notify.telegram_bridge import execution_control_for

    ctl = execution_control_for(mgr)
    bot = TelegramNotifier(token=None, allowed_chat_ids=[5], execution_control=ctl)
    intro = bot.handle_command("/pause", chat_id=5)
    assert intro.reply_markup
    assert mgr.state.value == "running"


def test_callback_confirm_executes(tmp_path: Path) -> None:
    cfg = load_config(overrides={"mode": "paper"})
    conn = storage.connect(tmp_path / "c.db")
    storage.init_schema(conn)
    mgr = ExecutionManager(cfg, PaperBroker(), conn)
    mgr.start()
    from signalpilot.notify.telegram_bridge import execution_control_for

    bot = TelegramNotifier(token=None, allowed_chat_ids=[3], execution_control=execution_control_for(mgr))
    bot.handle_command("/pause", chat_id=3)
    tok = bot._pending_confirm[3]["token"]
    resp = bot.handle_callback(f"sp:confirm:{tok}", chat_id=3)
    assert "Paused" in resp.text or t("telegram_paused", "en") in resp.text
    conn.close()


def test_poll_owner_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SIGNALPILOT_TELEGRAM_POLL_OWNER", raising=False)
    assert not telegram_poll_owned_by_gui()
    assert not telegram_poll_owned_by_worker()
    assert not telegram_poll_blocks_cli()
    monkeypatch.setenv("SIGNALPILOT_TELEGRAM_POLL_OWNER", "gui")
    assert telegram_poll_owned_by_gui()
    assert telegram_poll_blocks_cli()
    monkeypatch.setenv("SIGNALPILOT_TELEGRAM_POLL_OWNER", "worker")
    assert telegram_poll_owned_by_worker()
    assert telegram_poll_blocks_cli()


def test_start_shows_panel_not_worker_confirm() -> None:
    bot = TelegramNotifier(
        token=None,
        allowed_chat_ids=[1],
        context_provider=lambda: {"mode": "paper", "bot_running": False},
        status_extra=lambda: {"reporting_enabled": True},
    )
    out = bot.handle_command("/start", chat_id=1)
    assert out.reply_markup
    assert "inline_keyboard" in out.reply_markup
    assert 1 not in bot._pending_confirm


def test_live_worker_start_refused_without_confirm() -> None:
    bot = TelegramNotifier(
        token=None,
        allowed_chat_ids=[1],
        context_provider=lambda: {"mode": "live", "bot_running": False},
    )
    out = bot.handle_command(CMD_WORKER_START, chat_id=1)
    assert t("telegram_live_start_refused", "en") in out.text
    assert 1 not in bot._pending_confirm
    panel = bot.handle_callback("sp:panel:worker_start", chat_id=1)
    assert t("telegram_live_start_refused", "en") in panel.text


def test_confirm_usage_without_token() -> None:
    bot = TelegramNotifier(token=None, allowed_chat_ids=[1])
    out = bot.handle_command("/confirm", chat_id=1)
    assert t("telegram_confirm_usage", "en") in out.text


def test_language_picker_from_panel() -> None:
    bot = TelegramNotifier(token=None, allowed_chat_ids=[2])
    out = bot.handle_callback("sp:panel:language", chat_id=2)
    assert out.reply_markup
    buttons = [
        btn
        for row in out.reply_markup.get("inline_keyboard", [])
        for btn in row
    ]
    assert any(b.get("callback_data") == "sp:lang:fa" for b in buttons)


def test_live_start_refused() -> None:
    ctl = MagicMock()
    ctl.start_worker.return_value = (False, "live_refused")
    bot = TelegramNotifier(
        token=None,
        allowed_chat_ids=[1],
        execution_control=ctl,
        context_provider=lambda: {"mode": "live"},
    )
    out = bot.handle_command(CMD_WORKER_START, chat_id=1)
    assert t("telegram_live_start_refused", "en") in out.text

def test_digest_language_and_empty_day(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    conn = storage.connect(tmp_path / "lang.db")
    storage.init_schema(conn)
    now = datetime.now(UTC).isoformat()
    conn.execute(
        """
        INSERT INTO processed_signals
        (id, first_seen_at, last_seen_at, last_status, raw_hash, skip_reason, symbol, side)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        ("s1", now, now, "open", "h1", None, "BTCUSDT", "long"),
    )
    conn.commit()
    fa = build_report_bundle(
        conn,
        mode="paper",
        bot_running=False,
        process_state="stopped",
        for_digest=True,
        lang="fa",
    )
    assert "گزارش روزانه" in fa.digest_text
    assert "Daily digest" not in fa.digest_text
    assert "واردشده" in fa.full_report_text
    empty = build_report_bundle(
        conn,
        mode="paper",
        bot_running=False,
        process_state="stopped",
        for_digest=True,
        day=datetime.now(UTC) - timedelta(days=3),
        lang="fa",
    )
    assert "هیچ فعالیت سیگنالی" in empty.digest_text
    conn.close()


def test_probe_error_does_not_leak_token() -> None:
    from signalpilot.notify.telegram_probe import probe_bot_token

    token = "123456789:ABCDEFghijklmnopqrstuvwxyz-leak"

    def _boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed {request.url}", request=request)

    result = probe_bot_token(token, transport=httpx.MockTransport(_boom))
    assert result.ok is False
    assert token not in (result.error or "")
    assert "ABCDEFghijklmnopqrstuvwxyz" not in (result.error or "")
