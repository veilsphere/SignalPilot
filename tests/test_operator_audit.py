"""Operator audit log and honest entry-gate reporting."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from signalpilot.config import load_config
from signalpilot.emergency.engine import EmergencyEngine, EmergencyLevel
from signalpilot.gui.app import create_app
from signalpilot.gui.botctl import BotController, BotStatus
from signalpilot.gui.i18n import t
from signalpilot.gui.operator_context import entry_gate_status, operator_glance
from signalpilot.operator_audit import (
    append_operator_audit,
    format_berlin,
    infer_category,
    list_operator_audit,
    record_entry_gate_if_changed,
)
from signalpilot.regime.consumer import MarketRegimeConsumer
from signalpilot.signals.filters import SignalsFilterConfig, apply_filters
from signalpilot.signals.models import NormalizedSignal
from signalpilot.storage import db as storage
from tests.gui_login_helpers import ensure_gui_password_and_login


def test_format_berlin_converts_utc() -> None:
    out = format_berlin("2026-12-01T14:12:14+00:00")
    assert "15:12:14" in out
    assert "CET" in out or "CEST" in out


def test_append_and_filter(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    append_operator_audit(conn, action="login_ok", category="auth", actor="admin", source="login")
    append_operator_audit(
        conn,
        action="signal_skipped",
        category="trading",
        detail="abc BTC/USDT",
        reason="site_paper",
    )
    append_operator_audit(conn, action="http_error", category="errors", detail="GET /x -> 500")
    rows, total = list_operator_audit(conn, category="trading")
    assert total == 1
    assert rows[0]["action"] == "signal_skipped"
    assert "site_paper" in (rows[0]["detail"] or "")
    all_rows, all_total = list_operator_audit(conn)
    assert all_total == 3
    assert infer_category("login_fail") == "auth"


def test_redacts_token_in_detail(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    fake = "123456789:AAHfakeTokenValue_example-TEST"
    append_operator_audit(
        conn,
        action="http_error",
        category="errors",
        detail=f"GET https://api.telegram.org/bot{fake}/getUpdates",
    )
    rows, _ = list_operator_audit(conn)
    detail = rows[0]["detail"] or ""
    assert fake not in detail
    assert "AAHfakeTokenValue" not in detail


def test_entry_gate_records_only_changes(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    assert record_entry_gate_if_changed(conn, open=True, reason="open") is True
    assert record_entry_gate_if_changed(conn, open=True, reason="open") is False
    assert record_entry_gate_if_changed(conn, open=False, reason="worker_stopped") is True
    rows, total = list_operator_audit(conn, category="changes")
    assert total == 2
    assert "worker_stopped" in (rows[0]["detail"] or "")


def test_entry_gate_reasons(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    cfg = load_config(
        overrides={"mode": "live", "recovery": {"block_entries_until_reconciled": True}}
    )
    stopped = BotStatus(running=False)
    open_bot = BotStatus(running=True, pid=1)
    assert entry_gate_status(conn, cfg=cfg, bot=stopped, killed=False) == (False, "worker_stopped")
    assert entry_gate_status(conn, cfg=cfg, bot=open_bot, killed=True) == (False, "killed")
    EmergencyEngine(conn).trigger(EmergencyLevel.level_1, reason="test", trigger_key="t:l1")
    assert entry_gate_status(conn, cfg=cfg, bot=open_bot, killed=False)[0] is False
    EmergencyEngine(conn).clear_level_1(actor="test", source="test")
    assert entry_gate_status(conn, cfg=cfg, bot=open_bot, killed=False) == (True, "open")


def test_glance_explains_paper_filter(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    storage.upsert_processed(
        conn,
        signal_id="s1",
        status="open",
        raw_hash="h1",
        skip_reason="site_paper",
        symbol="BTC/USDT",
    )
    cfg = load_config(overrides={"mode": "live"})
    glance = operator_glance(conn, cfg=cfg, bot=BotStatus(running=True, pid=9), killed=False)
    assert glance["entry_gate_open"] is True
    assert glance["entry_filter_block"] == "site_paper"


def test_regime_transition_only_on_change(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    consumer = MarketRegimeConsumer(conn)
    consumer.ingest({"state": "CAUTION", "source": "mtb_api.mkt.v2"})
    consumer.ingest({"state": "CAUTION", "source": "mtb_api.mkt.v2"})
    consumer.ingest({"state": "HIGH_RISK", "source": "mtb_api.mkt.v2"})
    n = conn.execute(
        "SELECT COUNT(*) FROM state_transitions WHERE entity_type='regime'"
    ).fetchone()[0]
    assert int(n) == 2
    rows, _ = list_operator_audit(conn, category="system")
    actions = [r["action"] for r in rows]
    assert actions.count("regime_change") == 2


def test_split_skip_reasons() -> None:
    cfg = SignalsFilterConfig(drop_paper_or_inactive=True)
    paper = NormalizedSignal(
        id="p1", symbol="BTC/USDT", side="long", raw={"source": "paper_scan", "id": "p1"}
    )
    inactive = NormalizedSignal(
        id="i1",
        symbol="ETH/USDT",
        side="long",
        raw={"source": "library_signal_inactive", "id": "i1"},
    )
    assert apply_filters(paper, cfg, operator_mode="live").reason == "site_paper"
    assert apply_filters(inactive, cfg, operator_mode="live").reason == "signal_inactive"


def test_resume_l1_and_audit_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "configs").mkdir()
    (tmp_path / "data").mkdir()
    app = create_app(
        host="127.0.0.1",
        root=tmp_path,
        config_path=tmp_path / "configs" / "local.yaml",
        env_path=tmp_path / ".env",
        data_dir=tmp_path / "data",
        default_lang="en",
    )
    with TestClient(app) as client:
        ensure_gui_password_and_login(client, tmp_path / "data")
        page = client.get("/system/audit")
        assert page.status_code == 200
        assert t("panel_heading_audit", "en") in page.text
        assert t("audit_filter_errors", "en") in page.text
        # Login should have been recorded.
        assert "Signed in" in page.text or "login_ok" in page.text

        _cfg = load_config()
        # Default cfg may not point at this data dir; use the app db.
        from signalpilot.gui.configio import load_app_config

        _app_cfg = load_app_config(None)
        db_path = tmp_path / "data" / "signalpilot.db"
        conn = storage.connect(db_path)
        storage.init_schema(conn)
        EmergencyEngine(conn).trigger(
            EmergencyLevel.level_1, reason="test", trigger_key="gui-test:l1"
        )
        conn.close()

        home = client.get("/")
        assert home.status_code == 200
        assert t("operator_entries_reason_emergency", "en") in home.text
        assert t("operator_resume_l1", "en") in home.text

        _token = home.cookies.get("csrf_token") or ""
        # CSRF is in the form hidden field
        import re

        m = re.search(r'name="csrf_token" value="([^"]+)"', home.text)
        assert m
        resp = client.post(
            "/control/resume-l1",
            data={"csrf_token": m.group(1)},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        audit = client.get("/system/audit?filter=changes")
        assert audit.status_code == 200
        assert t("audit_action_resume_l1", "en") in audit.text


def test_botctl_pid_fallback_when_unit_inactive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SIGNALPILOT_TRADER_UNIT", "signalpilot-trader.service")
    ctl = BotController(tmp_path)
    # Fake an alive child pid without starting a process: write a likely PID (this test process).
    import os

    (tmp_path / "gui_bot.pid").write_text(str(os.getpid()) + "\n", encoding="utf-8")
    from unittest.mock import patch

    with patch("signalpilot.gui.botctl.unit_is_running") as probe:
        probe.return_value = type("P", (), {"running": False, "active_state": "inactive"})()
        status = ctl.status()
    assert status.running is True
    assert status.pid == os.getpid()


def test_glance_armed_label_follows_arm_file(tmp_path: Path) -> None:
    from signalpilot.gui.live_arm import arm_live_start

    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    cfg = load_config(overrides={"mode": "live", "data_dir": tmp_path.as_posix()})
    bot = BotStatus(running=True, pid=1)
    glance = operator_glance(conn, cfg=cfg, bot=bot, killed=False)
    assert glance["armed_label"] == "disarmed"
    arm_live_start(tmp_path)
    glance = operator_glance(conn, cfg=cfg, bot=bot, killed=False)
    assert glance["armed_label"] == "armed"
    glance = operator_glance(conn, cfg=cfg, bot=bot, killed=True)
    assert glance["armed_label"] == "disarmed"
