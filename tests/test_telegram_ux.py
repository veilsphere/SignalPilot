"""Telegram HTML formatting, skip summaries, and confirm UX."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx

from signalpilot.gui.i18n import t
from signalpilot.notify.telegram import CMD_WORKER_START, TelegramNotifier
from signalpilot.notify.telegram_reports import TELEGRAM_TEXT_LIMIT, build_report_bundle
from signalpilot.storage import db as storage


def test_send_uses_html_parse_mode() -> None:
    transport = httpx.MockTransport(
        lambda r: httpx.Response(200, json={"ok": True})
    )

    class T(httpx.MockTransport):
        def __init__(self) -> None:
            self.sent: list[dict] = []
            super().__init__(self._dispatch)

        def _dispatch(self, request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path.endswith("/sendMessage"):
                self.sent.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True})

    tx = T()
    bot = TelegramNotifier(token="1:abc", allowed_chat_ids=[1], transport=tx)
    bot.send("<b>ok</b>", chat_id=1)
    assert tx.sent
    assert tx.sent[0].get("parse_mode") == "HTML"


def test_report_escapes_html_in_symbol(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "esc.db")
    storage.init_schema(conn)
    now = datetime.now(UTC).isoformat()
    conn.execute(
        """
        INSERT INTO processed_signals
        (id, first_seen_at, last_seen_at, last_status, raw_hash, skip_reason, symbol, side)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        ("x1", now, now, "open", "h", None, "BTC<script>", "long"),
    )
    conn.commit()
    bundle = build_report_bundle(
        conn,
        mode="paper",
        bot_running=True,
        process_state="running",
        lang="en",
    )
    assert "&lt;script&gt;" in bundle.full_report_text
    assert "<script>" not in bundle.full_report_text
    conn.close()


def test_skip_summary_collapses_identical_reasons(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "skip.db")
    storage.init_schema(conn)
    now = datetime.now(UTC).isoformat()
    for i in range(16):
        conn.execute(
            """
            INSERT INTO processed_signals
            (id, first_seen_at, last_seen_at, last_status, raw_hash, skip_reason, symbol, side)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (f"p{i}", now, now, "skipped", f"h{i}", "site_paper", "ETHUSDT", "long"),
        )
    conn.commit()
    bundle = build_report_bundle(
        conn,
        mode="paper",
        bot_running=True,
        process_state="running",
        lang="en",
    )
    assert "16×" in bundle.full_report_text
    assert "site_paper" in bundle.full_report_text
    assert bundle.full_report_text.count("• p0") == 0
    conn.close()


def test_entry_gate_open_filtered_note(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "filt.db")
    storage.init_schema(conn)
    now = datetime.now(UTC).isoformat()
    conn.execute(
        """
        INSERT INTO processed_signals
        (id, first_seen_at, last_seen_at, last_status, raw_hash, skip_reason, symbol, side)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        ("s1", now, now, "skipped", "h", "site_paper", "BTCUSDT", "long"),
    )
    conn.commit()
    bundle = build_report_bundle(
        conn,
        mode="paper",
        bot_running=True,
        process_state="running",
        lang="en",
    )
    assert t("operator_entries_open_but_filtered", "en") in bundle.full_report_text
    conn.close()


def test_message_cap_under_limit(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "big.db")
    storage.init_schema(conn)
    now = datetime.now(UTC).isoformat()
    for i in range(200):
        conn.execute(
            """
            INSERT INTO processed_signals
            (id, first_seen_at, last_seen_at, last_status, raw_hash, skip_reason, symbol, side)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (f"b{i}", now, now, "skipped", f"h{i}", "site_paper", "ETHUSDT", "long"),
        )
    conn.commit()
    bundle = build_report_bundle(
        conn,
        mode="paper",
        bot_running=True,
        process_state="running",
        lang="en",
    )
    assert len(bundle.full_report_text) <= TELEGRAM_TEXT_LIMIT
    conn.close()


def test_confirm_keyboard_localized_fa() -> None:
    bot = TelegramNotifier(token=None, allowed_chat_ids=[1], chat_languages={1: "fa"})
    tok = bot.issue_confirm_token(1, "/pause")
    kb = bot._confirm_keyboard(tok, 1)
    labels = [b["text"] for row in kb["inline_keyboard"] for b in row]
    assert any("تأیید" in x for x in labels)
    assert any("لغو" in x for x in labels)


def test_live_start_still_refused() -> None:
    bot = TelegramNotifier(
        token=None,
        allowed_chat_ids=[1],
        context_provider=lambda: {"mode": "live", "bot_running": False},
    )
    out = bot.handle_command(CMD_WORKER_START, chat_id=1)
    assert t("telegram_live_start_refused", "en") in out.text
    assert 1 not in bot._pending_confirm

def _visible(html: str) -> str:
    import re

    return re.sub(r"<[^>]+>", "", html)


def _ctx(**overrides) -> dict:
    data = {
        "mode": "paper",
        "bot_running": True,
        "process_state": "running",
        "open_positions": 0,
        "emergency_level": 0,
        "regime": "NORMAL",
        "killed": False,
    }
    data.update(overrides)
    return data


def test_header_icons_and_mobile_compact() -> None:
    from signalpilot.notify.telegram_reports import (
        ICON_BRAND,
        ICON_EMERGENCY,
        ICON_GATE_CLOSED,
        ICON_GATE_OPEN,
        ICON_KILL_OFF,
        ICON_MODE,
        ICON_MODE_LIVE,
        ICON_POSITIONS,
        ICON_REGIME,
        ICON_REPORTING,
        ICON_TIME,
        ICON_WORKER_OFF,
        ICON_WORKER_ON,
        format_operator_status_html,
        format_welcome_html,
    )

    welcome = format_welcome_html(_ctx(), "en", reporting_enabled=True)
    assert welcome.count(ICON_BRAND) == 1
    assert welcome.count(t("telegram_brand", "en")) == 1
    assert "<pre>" not in welcome
    assert "Europe/Berlin" not in welcome
    assert "n/a" not in welcome.lower()
    assert "balance" not in welcome.lower()
    assert "pnl" not in welcome.lower()
    assert "connected" not in welcome.lower()
    for icon in (
        ICON_BRAND,
        ICON_MODE,
        ICON_WORKER_ON,
        ICON_GATE_OPEN,
        ICON_POSITIONS,
        ICON_TIME,
        ICON_EMERGENCY,
        ICON_REGIME,
        ICON_KILL_OFF,
        ICON_REPORTING,
    ):
        assert icon in welcome

    # Short, one-fact-per-line header (last-event/closed-reason excluded).
    header = format_operator_status_html(_ctx(), "en")
    for line in header.splitlines():
        visible = _visible(line)
        if visible.startswith(ICON_TIME) or "CET" in visible or "CEST" in visible:
            assert "Europe/Berlin" not in visible
        if visible.startswith("🕒"):
            continue
        if visible.startswith(ICON_GATE_CLOSED) and "—" in visible:
            continue
        assert len(visible) <= 42, visible

    live = format_operator_status_html(_ctx(mode="live"), "en")
    assert ICON_MODE_LIVE in live
    stopped = format_operator_status_html(_ctx(bot_running=False, process_state="failed"), "en")
    assert ICON_WORKER_OFF in stopped
    assert ICON_GATE_CLOSED in stopped
    assert "(failed)" in stopped
    assert "running (running)" not in header
    assert "(" not in _visible(
        [ln for ln in header.splitlines() if ln.startswith(ICON_WORKER_ON)][0]
    )

    fa = format_welcome_html(_ctx(), "fa", reporting_enabled=False)
    assert fa.count(ICON_BRAND) == 1
    assert "اروپا/برلین" not in fa
    assert t("telegram_welcome_reporting", "fa").format(reporting="خاموش") in fa
    assert "حالت" in fa and "کارگر" in fa


def test_report_digest_section_icons(tmp_path: Path) -> None:
    from signalpilot.notify.telegram_reports import (
        ICON_ACTIVITY,
        ICON_DIGEST,
        ICON_ENTERED,
        ICON_SKIPPED,
        build_report_bundle,
    )

    conn = storage.connect(tmp_path / "icons.db")
    storage.init_schema(conn)
    now = datetime.now(UTC).isoformat()
    conn.execute(
        """
        INSERT INTO processed_signals
        (id, first_seen_at, last_seen_at, last_status, raw_hash, skip_reason, symbol, side)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        ("s1", now, now, "skipped", "h", "site_paper", "BTC<script>", "long"),
    )
    conn.commit()
    bundle = build_report_bundle(
        conn,
        mode="paper",
        bot_running=True,
        process_state="running",
        lang="en",
    )
    assert ICON_ACTIVITY in bundle.full_report_text
    assert ICON_SKIPPED in bundle.full_report_text
    assert ICON_DIGEST in bundle.digest_text
    assert ICON_ENTERED in bundle.digest_text
    assert "&lt;script&gt;" in bundle.full_report_text
    assert "<script>" not in bundle.full_report_text
    assert "balance" not in bundle.full_report_text.lower()
    assert "pnl" not in bundle.full_report_text.lower()
    assert "Europe/Berlin" not in bundle.status_text
    conn.close()


def test_panel_and_confirm_button_icons() -> None:
    bot = TelegramNotifier(token=None, allowed_chat_ids=[1], chat_languages={1: "en"})
    labels = [b["text"] for row in bot._admin_panel_keyboard(1)["inline_keyboard"] for b in row]
    expected = {
        "📊 Status",
        "📋 Report",
        "📌 Positions",
        "💚 Health",
        "🌐 Language",
        "❓ Help",
        "⏸️ Pause entries",
        "▶️ Resume entries",
        "🟢 Start worker",
        "⏹️ Stop worker",
        "🚨 Emergency L2",
        "🏠 Menu",
    }
    assert expected <= set(labels)

    bot_fa = TelegramNotifier(token=None, allowed_chat_ids=[1], chat_languages={1: "fa"})
    tok = bot_fa.issue_confirm_token(1, "/pause")
    confirm_labels = [
        b["text"] for row in bot_fa._confirm_keyboard(tok, 1)["inline_keyboard"] for b in row
    ]
    assert any(x.startswith("✅") and "تأیید" in x for x in confirm_labels)
    assert any(x.startswith("❌") and "لغو" in x for x in confirm_labels)
    pause = bot_fa.handle_command("/pause", chat_id=1)
    assert pause.text.startswith("⏸️")
    assert "تأیید" in pause.text or "تایید" in pause.text
