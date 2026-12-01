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