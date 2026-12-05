"""Kill switch persistence across reconnect."""

from __future__ import annotations

from pathlib import Path

from signalpilot.config import load_config
from signalpilot.risk.limits import KillReason, RiskGuard
from signalpilot.storage import db as storage


def test_kill_switch_persists(tmp_path: Path) -> None:
    db_path = tmp_path / "risk.db"
    conn = storage.connect(db_path)
    storage.init_schema(conn)
    cfg = load_config()
    guard = RiskGuard(conn, cfg.risk)
    guard.kill(KillReason.manual)
    conn.close()

    conn2 = storage.connect(db_path)
    guard2 = RiskGuard(conn2, cfg.risk)
    assert guard2.state.killed is True
    assert guard2.state.reason == KillReason.manual
    ok, reason = guard2.can_open_new(open_positions=0)
    assert ok is False
    assert reason and reason.startswith("killed:")
    conn2.close()


def test_daily_loss_pauses_entries_by_default(tmp_path: Path) -> None:
    db_path = tmp_path / "risk2.db"
    conn = storage.connect(db_path)
    storage.init_schema(conn)
    cfg = load_config(
        overrides={"risk": {"daily_loss_limit_pct": 3.0, "on_daily_limit": "stop_new"}}
    )
    guard = RiskGuard(conn, cfg.risk)
    guard.observe_equity(10_000.0)
    guard.record_realized_pnl(-400.0, equity=10_000.0)  # -4%
    assert guard.state.killed is False
    ok, reason = guard.can_open_new(open_positions=0, equity=10_000.0)
    assert ok is False
    assert reason == "entries_paused"
    conn.close()


def test_daily_loss_flatten_still_kills(tmp_path: Path) -> None:
    db_path = tmp_path / "risk2b.db"
    conn = storage.connect(db_path)
    storage.init_schema(conn)
    cfg = load_config(
        overrides={"risk": {"daily_loss_limit_pct": 3.0, "on_daily_limit": "flatten"}}
    )
    guard = RiskGuard(conn, cfg.risk)
    guard.observe_equity(10_000.0)
    guard.record_realized_pnl(-400.0, equity=10_000.0)
    assert guard.state.killed is True
    assert guard.state.reason == KillReason.daily_loss
    conn.close()


def test_drawdown_triggers_kill(tmp_path: Path) -> None:
    db_path = tmp_path / "risk3.db"
    conn = storage.connect(db_path)
    storage.init_schema(conn)
    cfg = load_config(overrides={"risk": {"max_drawdown_pct": 8.0}})
    guard = RiskGuard(conn, cfg.risk)
    guard.observe_equity(10_000.0)
    guard.observe_equity(9_000.0)  # 10% DD
    assert guard.state.killed is True
    assert guard.state.reason == KillReason.max_drawdown
    conn.close()
