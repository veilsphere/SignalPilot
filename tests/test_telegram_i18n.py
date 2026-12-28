"""Telegram alert templates and language persistence."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from signalpilot.gui.app import create_app
from signalpilot.gui.i18n import clear_catalog_cache, t
from signalpilot.notify import templates as tpl
from signalpilot.notify.telegram import TelegramNotifier
from signalpilot.notify.telegram_lang import (
    clear_lang_store_cache,
    lang_store_path,
    resolve_chat_language,
    set_operator_language,
)
from signalpilot.notify.telegram_outbox import TelegramOutbox, outbox_db_path
from signalpilot.notify.trade_alerts import TradeAlerts
from signalpilot.storage import db as storage
from tests.gui_login_helpers import ensure_gui_password_and_login


@pytest.fixture
def gui_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIGNALPILOT_ENV_FILE", "")
    (tmp_path / "configs").mkdir()
    (tmp_path / "data").mkdir()
    cfg = tmp_path / "configs" / "local.yaml"
    cfg.write_text(
        "notifications:\n  enabled: true\n  telegram: true\n"
        "  telegram_chat_ids:\n    - 1906730953\n",
        encoding="utf-8",
    )
    return tmp_path


@pytest.fixture
def client(gui_root: Path) -> TestClient:
    app = create_app(
        host="127.0.0.1",
        root=gui_root,
        config_path=gui_root / "configs" / "local.yaml",
        env_path=gui_root / ".env",
        data_dir=gui_root / "data",
        default_lang="en",
    )
    with TestClient(app) as c:
        ensure_gui_password_and_login(c, gui_root / "data")
        yield c


def test_render_samples_en_and_fa() -> None:
    clear_catalog_cache()
    en = tpl.render_samples("en")
    fa = tpl.render_samples("fa")
    for key in en:
        assert fa[key]
    assert t("tg_entry_filled", "en") in en["entry_filled"]
    assert t("tg_entry_filled", "fa") in fa["entry_filled"]
    assert "Entry filled" in en["entry_filled"]
    assert "ورود پر شد" in fa["entry_filled"]
    assert t("tg_entry_expired", "en") in en["entry_expired"]
    assert t("tg_entry_expired", "fa") in fa["entry_expired"]
    assert t("tg_entry_skipped", "fa") not in fa["entry_expired"]
    assert t("tg_reason_tp1_exchange", "fa") in fa["position_closed"]
    assert "TP1 on exchange" not in fa["position_closed"]


def test_fa_reason_phrases_localized() -> None:
    clear_catalog_cache()
    dup = tpl.render_entry_skipped(
        signal_id="a",
        symbol="X",
        side="long",
        reason="Duplicate signal within coalesce window",
        reason_code="duplicate_signal",
        lang="fa",
    )
    assert t("tg_reason_duplicate_signal", "fa") in dup
    assert "Duplicate signal within coalesce window" not in dup
    assert "<i>(duplicate_signal)</i>" in dup
    expired = tpl.render_entry_skipped(
        signal_id="b",
        symbol="Y",
        side="long",
        reason="Entry order expired after 3600s",
        reason_code="entry_expired",
        lang="fa",
    )
    assert t("tg_reason_entry_expired", "fa").format(seconds=3600) in expired
    assert "3600 ثانیه" in expired
    assert "3600ثانیه" not in expired
    assert "Entry order expired after 3600s" not in expired
    close = tpl.render_position_closed(
        signal_id="c",
        symbol="Z",
        side="short",
        reason="tp1",
        lang="fa",
    )
    assert t("tg_reason_tp1", "fa") in close
    assert "tp1" not in close or t("tg_reason_tp1", "fa") in close


def test_fa_templates_escape_html() -> None:
    text = tpl.render_entry_skipped(
        signal_id="x",
        symbol="A<&>",
        side="long",
        reason="bad",
        lang="fa",
    )
    assert "&lt;" in text
    assert "<&>" not in text


def test_resolve_chat_language_precedence_and_reload(tmp_path: Path) -> None:
    clear_lang_store_cache()
    path = lang_store_path(tmp_path)
    path.write_text(
        json.dumps({"default": "en", "7": "fa", "9": "de"}),
        encoding="utf-8",
    )
    assert resolve_chat_language(tmp_path, 7) == "fa"
    assert resolve_chat_language(tmp_path, 9) == "de"
    assert resolve_chat_language(tmp_path, 99) == "en"
    time.sleep(0.05)
    path.write_text(json.dumps({"default": "fa", "7": "fa"}), encoding="utf-8")
    clear_lang_store_cache()
    assert resolve_chat_language(tmp_path, 99) == "fa"


def test_gui_lang_route_writes_store_and_cookie(client: TestClient, gui_root: Path) -> None:
    import re

    r_get = client.get("/lang/fa", follow_redirects=False)
    assert r_get.status_code == 303
    assert r_get.cookies.get("lang") == "fa"
    assert not lang_store_path(gui_root / "data").exists()
    page = client.get("/")
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', page.text)
    assert m is not None
    r = client.post("/lang/fa", data={"csrf_token": m.group(1)}, follow_redirects=False)
    assert r.status_code == 303
    assert r.cookies.get("lang") == "fa"
    store = json.loads(lang_store_path(gui_root / "data").read_text(encoding="utf-8"))
    assert store.get("default") == "fa"
    assert store.get("1906730953") == "fa"


def test_notifier_picks_lang_without_restart(tmp_path: Path) -> None:
    clear_lang_store_cache()
    set_operator_language(tmp_path, "fa", [42])
    bot = TelegramNotifier(
        token=None,
        allowed_chat_ids=[42],
        data_dir=tmp_path,
        use_outbox=False,
    )
    assert bot._lang(42) == "fa"
    set_operator_language(tmp_path, "en", [42])
    clear_lang_store_cache()
    assert bot._lang(42) == "en"


def test_trade_alerts_dedupe_survives_restart(tmp_path: Path) -> None:
    outbox = TelegramOutbox(outbox_db_path(tmp_path))
    sent: list[str] = []

    def first() -> TradeAlerts:
        return TradeAlerts(sent.append, lang=lambda: "en", outbox=outbox)

    a1 = first()
    a1.alert("venue_closed_site_open", "s1", "msg1", extra="site_still_open")
    assert len(sent) == 1
    a2 = first()
    a2.alert("venue_closed_site_open", "s1", "msg1", extra="site_still_open")
    assert len(sent) == 1


def test_operator_closed_skips_venue_site_open_alert(stack) -> None:  # type: ignore[no-untyped-def]
    from signalpilot.notify.trade_alerts import TradeAlerts
    from signalpilot.signals.models import SignalListPage
    from tests.test_reconciler import _advance, _sig

    mgr, _ad, mtb, rec, sent, conn, clock = stack
    sid = "live-op"
    storage.upsert_processed(
        conn, signal_id=sid, status="open", raw_hash="h", symbol="BTCUSDT", side="long"
    )
    storage.mark_signal_locally_closed(conn, sid)
    conn.execute(
        "INSERT INTO risk_audit (action, detail, created_at) VALUES (?, ?, ?)",
        ("operator_close", f"{sid} BTCUSDT", "2020-01-01T00:00:00+00:00"),
    )
    conn.commit()
    mtb.pages = [SignalListPage(items=[_sig(sid)], raw_items=[], has_more=False)]
    mgr.trade_alerts = TradeAlerts(sent.append, lang=lambda: "en")
    _advance(rec, clock)
    rec.tick()
    assert sent == []


def test_outbox_digest_header_localized(tmp_path: Path) -> None:
    from signalpilot.notify.telegram_lang import save_chat_language

    save_chat_language(tmp_path, 5, "fa")
    outbox = TelegramOutbox(outbox_db_path(tmp_path))
    batch = {
        "texts": ["a", "b"],
        "coalesce_key": "skips",
        "parse_mode": "HTML",
        "reply_markup_json": None,
        "chat_id": 5,
    }
    text, mode, _ = outbox._build_payload(batch)  # noqa: SLF001
    assert mode == "HTML"
    assert t("tg_digest_title", "fa") in text
