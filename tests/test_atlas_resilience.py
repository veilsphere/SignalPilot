"""Isolated Paper/Mock resilience (A14), reason glossary (A13), and dependency constraints
(A11) tests."""

from __future__ import annotations

from pathlib import Path

from signalpilot.config import default_config
from signalpilot.gui.botctl import BotStatus
from signalpilot.gui.reason_glossary import reason_label
from signalpilot.gui.risk_ux import header_indicators, risk_first_screen
from signalpilot.storage import db


def test_a13_reason_glossary_known_and_unknown() -> None:
    assert reason_label(None, "en") == "—"
    assert reason_label("—", "fa") == "—"
    assert "expired" in reason_label("entry_expired", "en").lower()
    assert "margin" in reason_label("insufficient_free_margin", "en").lower()
    unk = reason_label("custom_weird_code_99", "en")
    assert "custom_weird_code_99" in unk


def test_a14_duplicate_signal_idempotency_and_partial_fill_protection(tmp_path: Path) -> None:
    db_path = tmp_path / "paper_resilience.db"
    conn = db.connect(db_path)
    db.init_schema(conn)

    # Duplicate upsert of the same signal_id must remain idempotent (single open position)
    for _ in range(2):
        db.upsert_position(
            conn,
            signal_id="sig-dup-1",
            symbol="BTC/USDT",
            side="long",
            qty=0.25,
            entry_price=65000.0,
            status="open",
            has_stop=True,
        )
    open_pos = db.list_open_positions(conn)
    assert len(open_pos) == 1
    assert open_pos[0]["signal_id"] == "sig-dup-1"
    assert open_pos[0]["has_stop"] in (1, True)

    # Partial fill update keeps position tracked and protected
    db.upsert_position(
        conn,
        signal_id="sig-dup-1",
        symbol="BTC/USDT",
        side="long",
        qty=0.5,
        entry_price=65000.0,
        status="open",
        has_stop=True,
    )
    assert len(db.list_open_positions(conn)) == 1
    assert db.list_open_positions(conn)[0]["qty"] == 0.5

    # Simulate restart / reconnect: close and reopen DB, verify state and risk snapshot survive
    db.insert_decision_snapshot(
        conn,
        signal_id="sig-dup-1",
        equity_usdt=5000.0,
        budget_usdt=100.0,
        open_risk_usdt=25.0,
        pending_risk_usdt=0.0,
    )
    conn.close()

    conn2 = db.connect(db_path)
    try:
        pos_after = db.list_open_positions(conn2)
        assert len(pos_after) == 1
        rfs = risk_first_screen(conn2, cfg=default_config(), glance={}, balance={"amount": 5000.0})
        assert rfs["risk_known"] is True
        assert rfs["filled_exposure"] == 1
        assert rfs["unprotected_count"] == 0
    finally:
        conn2.close()


def test_a14_worker_stopped_and_killed_fail_closed(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "stopped.db")
    db.init_schema(conn)
    cfg = default_config()
    stopped = BotStatus(running=False, pid=None)
    h = header_indicators(
        cfg=cfg,
        bot=stopped,
        glance={
            "entry_gate_open": False,
            "entry_gate_reason": "worker_stopped",
            "reconcile_state": "ok",
        },
        conn=conn,
    )
    assert h["engine_status"] == "stopped"
    assert h["orders_allowed"] is False
    h_killed = header_indicators(
        cfg=cfg,
        bot=BotStatus(running=True, pid=99),
        glance={"entry_gate_open": True, "killed": True, "reconcile_state": "ok"},
        conn=conn,
    )
    assert h_killed["orders_allowed"] is False
    conn.close()


def test_a11_constraints_lockfile_present_and_pins_core_deps() -> None:
    cfile = Path("constraints.txt")
    assert cfile.is_file(), "constraints.txt lockfile missing"
    text = cfile.read_text(encoding="utf-8").lower()
    for pkg in ("fastapi==", "uvicorn==", "jinja2==", "pydantic==", "filelock=="):
        assert pkg in text, f"Missing pinned constraint for {pkg}"
    assert "orjson==" not in text, "orjson must remain excluded from constraints.txt"
