"""Regression tests for A02/A03/A08 (operator safety & header indicators), A04 (risk
breakdown), and A05 (PnL timeline)."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from signalpilot.config import default_config
from signalpilot.gui.app import create_app
from signalpilot.gui.botctl import BotStatus
from signalpilot.gui.performance_view import build_performance_view
from signalpilot.gui.risk_ux import (
    header_indicators,
    redacted_risk_export,
    risk_breakdown,
)
from signalpilot.storage import db
from tests.gui_login_helpers import ensure_gui_password_and_login


def test_a02_a08_header_indicators_separate_states_and_fail_closed(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "ind.db")
    db.init_schema(conn)
    cfg = default_config()
    bot = BotStatus(running=True, pid=1234)

    # Unknown reconcile + no sync -> never healthy/green, orders_allowed fail-closed
    h_unk = header_indicators(
        cfg=cfg,
        bot=bot,
        glance={"entry_gate_open": True, "reconcile_state": "unavailable"},
        conn=conn,
    )
    assert h_unk["signal_feed_state"] == "unknown"
    assert h_unk["signal_feed_healthy"] is False
    assert h_unk["reconcile_state"] == "unknown"
    assert h_unk["orders_allowed"] is False
    assert h_unk["status_reliable"] is False
    assert h_unk["as_of"].endswith("Z")
    assert h_unk["account_scope"].startswith(f"{cfg.exchange.name}:paper:")

    # Reconcile OK does NOT make missing signal feed healthy (A08 separation)
    h_sep = header_indicators(
        cfg=cfg, bot=bot, glance={"entry_gate_open": True, "reconcile_state": "ok"}, conn=conn
    )
    assert h_sep["reconcile_state"] == "healthy"
    assert h_sep["signal_feed_state"] == "unknown"
    assert h_sep["signal_feed_healthy"] is False
    assert h_sep["orders_allowed"] is True
    conn.close()


def test_a03_operator_safety_partial_requires_auth_and_renders_scope(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    app = create_app(
        root=tmp_path,
        config_path=tmp_path / "local.yaml",
        env_path=tmp_path / ".env",
        data_dir=tmp_path / "data",
    )
    with TestClient(app) as c:
        ensure_gui_password_and_login(c, tmp_path / "data")
        r = c.get("/partials/operator-safety")
        assert r.status_code == 200
        assert 'id="operator-safety-root"' in r.text
        assert "data-as-of=" in r.text
        assert "data-account-scope=" in r.text
        assert "data-reconcile-state=" in r.text
        assert "data-feed-state=" in r.text


def test_a04_risk_breakdown_distinguishes_exact_estimate_unknown_and_export(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "rb.db")
    db.init_schema(conn)
    cfg = default_config()
    db.upsert_position(
        conn,
        signal_id="sig-no-risk",
        symbol="ETH/USDT",
        side="long",
        qty=1.0,
        entry_price=2000.0,
        status="open",
        has_stop=True,
    )
    # No snapshot -> unknown risk must be None (never 0.0)
    rows_unk = risk_breakdown(conn, cfg=cfg)
    assert len(rows_unk) == 1
    assert rows_unk[0]["contribution_usdt"] is None
    assert rows_unk[0]["risk_source"] == "unknown"
    assert rows_unk[0]["is_estimate"] is False
    assert rows_unk[0]["account_scope"].startswith(f"{cfg.exchange.name}:paper:")

    # Aggregate-only snapshot -> explicitly labeled estimate
    db.insert_decision_snapshot(
        conn,
        signal_id="sig-no-risk",
        equity_usdt=1000,
        budget_usdt=20,
        open_risk_usdt=10,
        pending_risk_usdt=0,
        contributors_json=json.dumps({"open": 10.0, "signal_ids": ["sig-no-risk"]}),
    )
    rows_est = risk_breakdown(conn, cfg=cfg)
    assert rows_est[0]["contribution_usdt"] == 10.0
    assert rows_est[0]["risk_source"] == "estimate"
    assert rows_est[0]["is_estimate"] is True

    # Export matches UI semantics
    exp = redacted_risk_export(
        conn, cfg=cfg, glance={}, balance={"amount": 1000}, bot=BotStatus(running=False, pid=None)
    )
    assert exp["breakdown"][0]["is_estimate"] is True
    assert exp["breakdown"][0]["risk_source"] == "estimate"
    assert exp["risk"]["account_scope"] == exp["header"]["account_scope"]
    conn.close()


def test_a05_pnl_timeline_scoped_and_no_unscoped_session_storage(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "pnl.db")
    db.init_schema(conn)
    cfg = default_config()
    view = build_performance_view(conn, cfg=cfg)
    assert view.account_scope == f"{cfg.exchange.name}:{cfg.mode.value}:{cfg.exchange.market_type}"
    assert view.as_of and view.as_of.endswith("Z")
    assert view.pnl_available is False
    conn.close()

    js = Path("signalpilot/gui/static/app.js").read_text(encoding="utf-8")
    assert 'sessionStorage.setItem("sp_pnl_samples"' not in js
    assert "Europe/Berlin" not in js
