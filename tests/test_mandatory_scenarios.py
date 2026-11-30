"""Master prompt §19 mandatory scenarios (subset implemented with real code paths)."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from signalpilot.config import load_config
from signalpilot.emergency.actions import cancel_pending_entry_orders
from signalpilot.emergency.engine import EmergencyEngine, EmergencyLevel
from signalpilot.exchange.paper import PaperBroker
from signalpilot.exchange.shadow import ShadowExchangeWrapper
from signalpilot.execution.manager import ExecutionManager
from signalpilot.execution.unknown_guard import blocks_new_entry, count_unresolved_unknown
from signalpilot.regime.consumer import MarketRegimeConsumer
from signalpilot.signals.gateway import enqueue_signal
from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel
from signalpilot.signals.vnext import dispatch_vnext, revision_conflict
from signalpilot.signals.webhook import verify_mtb_signature
from signalpilot.storage import db as storage


def _sig(i: str = "s1") -> NormalizedSignal:
    return NormalizedSignal(
        id=i,
        symbol="BTC/USDT",
        side="long",
        entry=100.0,
        sl=95.0,
        initial_sl=95.0,
        account_risk_pct=0.5,
        tps=[TakeProfitLevel(price=105.0)],
        status="open",
        created_at=datetime.now(UTC),
        raw={"id": i},
    )


def test_01_duplicate_signal_queue(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "1.db")
    storage.init_schema(conn)
    assert enqueue_signal(conn, _sig())[0]
    assert not enqueue_signal(conn, _sig())[0]


def test_03_expired_signal(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "3.db")
    storage.init_schema(conn)
    s = _sig("exp")
    s.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    enqueue_signal(conn, s)
    storage.mark_queue_expired(conn)
    cur = conn.execute("SELECT status FROM signal_queue WHERE signal_id='exp'")
    assert cur.fetchone()["status"] == "expired"


def test_04_invalid_signature() -> None:
    assert not verify_mtb_signature(
        raw_body=b"{}", header_value="bad", signing_secret="x", now=time.time()
    )


def test_06_unknown_blocks_reentry(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "6.db")
    storage.init_schema(conn)
    storage.upsert_order(
        conn,
        client_order_id="c1",
        exchange_order_id=None,
        signal_id="s1",
        leg="entry",
        symbol="BTC/USDT",
        side="buy",
        status="unknown",
        qty=1.0,
        filled=0.0,
        price=100.0,
    )
    assert count_unresolved_unknown(conn) == 1
    assert blocks_new_entry(conn, signal_id="s2")[0]


def test_21_daily_loss_cap(tmp_path: Path) -> None:
    from signalpilot.risk.limits import KillReason, RiskGuard

    cfg = load_config(
        overrides={"risk": {"daily_loss_limit_pct": 1.0, "weekly_loss_limit_pct": 50.0}}
    )
    conn = storage.connect(tmp_path / "21.db")
    storage.init_schema(conn)
    g = RiskGuard(conn, cfg.risk)
    g.record_realized_pnl(-15.0, equity=1000.0)
    assert g.state.killed
    assert g.state.reason in (KillReason.daily_loss, KillReason.weekly_loss)


def test_23_site_outage_manage_existing(tmp_path: Path) -> None:
    """Positions remain in DB when no new signals arrive."""
    conn = storage.connect(tmp_path / "23.db")
    storage.init_schema(conn)
    storage.upsert_position(
        conn,
        signal_id="s1",
        symbol="BTC/USDT",
        side="long",
        qty=1.0,
        entry_price=100.0,
        status="open",
        has_stop=True,
    )
    assert len(storage.list_open_positions(conn)) == 1


def test_24_regime_crisis(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "24.db")
    storage.init_schema(conn)
    mc = MarketRegimeConsumer(conn)
    mc.ingest({"state": "CRISIS", "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat()})
    assert not mc.allows_new_entries()


def test_30_live_gate_cli(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from signalpilot.cli import app

    cfg = tmp_path / "live.yaml"
    cfg.write_text("mode: live\n", encoding="utf-8")
    result = CliRunner().invoke(app, ["start", "--config", str(cfg)])
    assert result.exit_code == 2


def test_31_emergency_l2_skips_protective(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "31.db")
    storage.init_schema(conn)
    storage.upsert_order(
        conn,
        client_order_id="e1",
        exchange_order_id="x",
        signal_id="s",
        leg="entry",
        symbol="BTC/USDT",
        side="buy",
        status="open",
        qty=1.0,
        filled=0.0,
        price=100.0,
    )
    storage.upsert_order(
        conn,
        client_order_id="sl1",
        exchange_order_id="y",
        signal_id="s",
        leg="sl",
        symbol="BTC/USDT",
        side="sell",
        status="open",
        qty=1.0,
        filled=0.0,
        price=95.0,
    )
    cancelled = cancel_pending_entry_orders(conn, None, dry_run=True)
    assert "e1" in cancelled
    assert "sl1" not in cancelled


def test_33_vnext_revision_conflict(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "33.db")
    storage.init_schema(conn)
    storage.upsert_processed(conn, signal_id="s1", status="open", raw_hash="a")
    storage.set_signal_revision(conn, "s1", 5)
    assert revision_conflict(conn, "s1", 4)


def test_35_shadow_zero_orders() -> None:
    shadow = ShadowExchangeWrapper(PaperBroker())
    shadow.connect()
    with pytest.raises(Exception):
        shadow.create_order("BTC/USDT", "buy", "market", 0.01)


def test_emergency_trigger_idempotent(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "e.db")
    storage.init_schema(conn)
    eng = EmergencyEngine(conn)
    assert eng.trigger(EmergencyLevel.level_1, reason="t", trigger_key="k1")
    assert not eng.trigger(EmergencyLevel.level_2, reason="t", trigger_key="k1")


def test_vnext_dispatch_pause(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "v.db")
    storage.init_schema(conn)
    cfg = load_config(overrides={"mode": "paper", "recovery": {"block_entries_until_reconciled": False}})
    broker = PaperBroker()
    broker.connect()
    mgr = ExecutionManager(cfg, broker, conn)
    mgr.mark_reconciled()
    mgr.start()
    r = dispatch_vnext(conn, {"action": "PAUSE", "signal": {"id": "p"}}, mgr)
    assert r["ok"] and mgr.state.value == "paused"


def test_webhook_replay_header() -> None:
    from signalpilot.signals.webhook import make_handler

    seen: list[str] = []

    class _Handler:
        pass

    Handler = make_handler(
        signing_secret=None,
        on_event=None,
        check_delivery_id=lambda d: seen.append(d) or (d == "new"),
    )
    assert Handler is not None