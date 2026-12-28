"""Tests for the evidence-based Troubleshooting Center (Section 6)."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from signalpilot.config import Mode, default_config
from signalpilot.gui.app import create_app
from signalpilot.gui.botctl import BotStatus
from signalpilot.gui.troubleshooting import (
    DIAGNOSTIC_CODES,
    build_troubleshooting_report,
)
from signalpilot.gui.troubleshooting_routes import reset_troubleshooting_rate_limit
from signalpilot.storage import db
from tests.gui_login_helpers import ensure_gui_password_and_login


def _init_db(tmp_path: Path):
    conn = db.connect(tmp_path / "ts.db")
    db.init_schema(conn)
    return conn


def test_troubleshooting_covers_all_15_conditions_and_never_fabricates_ok(tmp_path: Path) -> None:
    conn = _init_db(tmp_path)
    cfg = default_config()
    report = build_troubleshooting_report(
        conn, cfg=cfg, bot=BotStatus(running=False, pid=None), live_armed=False
    )
    codes = [item["code"] for item in report["items"]]
    assert len(codes) == 15
    assert tuple(codes) == DIAGNOSTIC_CODES
    assert report["as_of"].endswith("Z")
    by_code = {item["code"]: item for item in report["items"]}

    assert by_code["worker_stopped"]["status"] == "detected"
    assert by_code["worker_stopped"]["severity"] == "critical"
    assert by_code["paper_mode_active"]["status"] == "detected"
    assert by_code["no_signals_from_mtb"]["status"] == "detected"
    assert by_code["account_state_not_synced"]["status"] == "detected"
    assert by_code["unknown_insufficient_data"]["status"] == "unknown"
    conn.close()


def test_troubleshooting_detects_evidence_and_redacts_secrets(tmp_path: Path) -> None:
    conn = _init_db(tmp_path)
    cfg = default_config()
    cfg.mode = Mode.live

    rows = [
        ("s1", "skipped", "401 invalid_api_key api_key=SUPER_SECRET_123"),
        ("s2", "skipped", "exchange connection timed out 503"),
        ("s3", "expired", "entry_expired after TTL"),
        ("s4", "skipped", "insufficient_balance for notional"),
        ("s5", "skipped", "unsupported_symbol DOGE2/USDT"),
        ("s6", "skipped", "risk_blocked portfolio_cap reached"),
        ("s7", "skipped", "guardian circuit_breaker active"),
        ("s8", "skipped", "429 rate_limit exceeded"),
    ]
    for sid, st, rsn in rows:
        conn.execute(
            "INSERT INTO processed_signals "
            "(id, first_seen_at, last_seen_at, last_status, raw_hash, skip_reason, symbol, side) "
            "VALUES (?, '2026-12-28T07:00:00Z', '2026-12-28T07:00:00Z', ?, 'h', ?, 'ETH/USDT', 'buy')",  # noqa: E501
            (sid, st, rsn),
        )
    conn.execute(
        "INSERT INTO orders "
        "(client_order_id, signal_id, leg, symbol, side, status, qty, filled, price, created_at, updated_at) "  # noqa: E501
        "VALUES ('cid1', 's9', 'entry', 'ETH/USDT', 'buy', 'rejected', 1.0, 0.0, 1550.0, "
        "'2026-12-28T07:01:00Z', '2026-12-28T07:01:00Z')"
    )
    conn.commit()

    report = build_troubleshooting_report(
        conn, cfg=cfg, bot=BotStatus(running=True, pid=4242), live_armed=False
    )
    by_code = {item["code"]: item for item in report["items"]}

    assert by_code["worker_stopped"]["status"] == "ok"
    assert by_code["invalid_api_key"]["status"] == "detected"
    assert "SUPER_SECRET_123" not in by_code["invalid_api_key"]["evidence_detail"]
    assert "[REDACTED]" in by_code["invalid_api_key"]["evidence_detail"]
    assert by_code["exchange_disconnected"]["status"] == "detected"
    assert by_code["signal_expired"]["status"] == "detected"
    assert by_code["insufficient_balance"]["status"] == "detected"
    assert by_code["order_rejected_by_exchange"]["status"] == "detected"
    assert by_code["unsupported_symbol"]["status"] == "detected"
    assert by_code["risk_settings_blocked"]["status"] == "detected"
    assert by_code["guardian_blocked"]["status"] == "detected"
    assert by_code["live_account_disabled"]["status"] == "detected"
    assert by_code["api_rate_limit_hit"]["status"] == "detected"
    assert by_code["paper_mode_active"]["status"] == "ok"
    conn.close()


def test_troubleshooting_routes_auth_html_and_rate_limit(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    reset_troubleshooting_rate_limit()
    data_dir = tmp_path / "data"
    app = create_app(
        root=tmp_path,
        config_path=tmp_path / "local.yaml",
        env_path=tmp_path / ".env",
        data_dir=data_dir,
    )
    with TestClient(app) as c:
        assert c.get("/api/troubleshooting", follow_redirects=False).status_code in (401, 303)
        r_html = c.get("/system/troubleshooting", follow_redirects=False)
        assert r_html.status_code == 303
        assert "/login" in r_html.headers["location"]

        ensure_gui_password_and_login(c, data_dir)

        page = c.get("/system/troubleshooting")
        assert page.status_code == 200
        assert "Troubleshooting Center" in page.text
        for code in DIAGNOSTIC_CODES:
            assert code in page.text

        api_res = c.get("/api/troubleshooting")
        assert api_res.status_code == 200
        assert api_res.headers.get("cache-control") == "no-store"
        payload = api_res.json()
        assert len(payload["items"]) == 15
        assert payload["summary"]["total"] == 15

        got_429 = False
        for _ in range(35):
            resp = c.get("/api/troubleshooting")
            if resp.status_code == 429:
                got_429 = True
                assert "retry-after" in resp.headers
                break
        assert got_429, "Expected 429 rate limit on /api/troubleshooting"
    reset_troubleshooting_rate_limit()
