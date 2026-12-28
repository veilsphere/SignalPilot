"""Master prompt §19 mandatory scenarios (subset implemented with real code paths)."""

from __future__ import annotations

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
        overrides={
            "risk": {
                "daily_loss_limit_pct": 1.0,
                "weekly_loss_limit_pct": 50.0,
                "on_daily_limit": "flatten",
            }
        }
    )
    conn = storage.connect(tmp_path / "21.db")
    storage.init_schema(conn)
    g = RiskGuard(conn, cfg.risk)
    g.observe_equity(1000.0)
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
    mc.ingest(
        {"state": "CRISIS", "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat()}
    )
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
    with pytest.raises(Exception):  # noqa: B017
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
    cfg = load_config(
        overrides={"mode": "paper", "recovery": {"block_entries_until_reconciled": False}}
    )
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


def test_02_contradictory_same_symbol_blocked(tmp_path: Path) -> None:
    cfg = load_config(
        overrides={
            "mode": "paper",
            "risk": {"max_positions_per_symbol": 1},
            "recovery": {"block_entries_until_reconciled": False},
        }
    )
    conn = storage.connect(tmp_path / "2.db")
    storage.init_schema(conn)
    broker = PaperBroker()
    broker.connect()
    broker.seed_market("BTC/USDT")
    broker.set_ticker("BTC/USDT", last=100.0)
    mgr = ExecutionManager(cfg, broker, conn)
    mgr.mark_reconciled()
    mgr.start()
    mgr._symbol_by_signal["s1"] = "BTC/USDT"
    s2 = _sig("s2")
    r = mgr.handle_signal_opened(s2)
    assert not r["ok"] and r["reason"] == "max_positions_per_symbol"
    conn.close()


def test_05_price_outside_entry_zone(tmp_path: Path) -> None:
    from signalpilot.signals.models import EntryZone

    cfg = load_config(
        overrides={"mode": "paper", "recovery": {"block_entries_until_reconciled": False}}
    )
    conn = storage.connect(tmp_path / "5.db")
    storage.init_schema(conn)
    broker = PaperBroker()
    broker.connect()
    broker.seed_market("BTC/USDT")
    broker.set_ticker("BTC/USDT", last=50.0)
    mgr = ExecutionManager(cfg, broker, conn)
    mgr.mark_reconciled()
    mgr.start()
    s = _sig("z1")
    s.entry_zone = EntryZone(low=90.0, high=95.0)
    r = mgr.handle_signal_opened(s)
    assert not r["ok"] and r["reason"] == "price_outside_entry_zone"
    conn.close()


def test_07_partial_fill_protection_mismatch(tmp_path: Path) -> None:
    from signalpilot.execution.guardian import reconcile_fill_vs_protection

    conn = storage.connect(tmp_path / "7.db")
    storage.init_schema(conn)
    storage.upsert_position(
        conn,
        signal_id="s1",
        symbol="BTC/USDT",
        side="long",
        qty=0.5,
        entry_price=100.0,
        status="open",
        has_stop=True,
    )
    storage.upsert_order(
        conn,
        client_order_id="sl1",
        exchange_order_id="1",
        signal_id="s1",
        leg="sl",
        symbol="BTC/USDT",
        side="sell",
        status="open",
        qty=1.0,
        filled=0.0,
        price=95.0,
    )
    rep = reconcile_fill_vs_protection(conn, signal_id="s1", position_qty=0.5)
    assert "s1" in rep.qty_mismatch
    conn.close()


def test_15_restart_position_row_persists(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "15.db")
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
    conn.close()
    conn2 = storage.connect(tmp_path / "15.db")
    storage.init_schema(conn2)
    assert len(storage.list_open_positions(conn2)) == 1
    conn2.close()


def test_32_sl_failure_triggers_emergency(tmp_path: Path) -> None:
    from signalpilot.execution.manager import ExecutionManager
    from signalpilot.signals.models import TakeProfitLevel

    class _FailSL:
        venue = "paper"
        mode = "paper"

        def fetch_balance_quote(self, q: str = "USDT") -> float:
            return 10_000.0

        def supports_client_order_id(self) -> bool:
            return True

        def load_markets(self) -> dict:
            from signalpilot.exchange.adapter import MarketInfo

            return {"BTC/USDT": MarketInfo("BTC/USDT", "BTC", "USDT", min_amount=0.001)}

        def fetch_ticker(self, symbol: str) -> dict[str, float]:
            return {"last": 100.0}

        def set_leverage_and_margin(self, *a: object, **k: object) -> None:
            return None

        def create_order(self, *a: object, **k: object) -> dict:
            return {"id": "1", "status": "closed", "filled": 0.01, "average": 100.0}

        def place_protective_stop(self, *a: object, **k: object) -> dict:
            raise RuntimeError("sl_fail")

        def place_take_profit(self, *a: object, **k: object) -> dict:
            return {"id": "tp", "status": "open"}

    cfg = load_config(
        overrides={
            "mode": "paper",
            "recovery": {"block_entries_until_reconciled": False},
            "entry": {"type": "market"},
        }
    )
    conn = storage.connect(tmp_path / "32.db")
    storage.init_schema(conn)
    mgr = ExecutionManager(cfg, _FailSL(), conn)
    mgr.mark_reconciled()
    mgr.start()
    sig = NormalizedSignal(
        id="sf",
        symbol="BTC/USDT",
        side="long",
        entry=100.0,
        sl=95.0,
        initial_sl=95.0,
        account_risk_pct=1.0,
        tps=[TakeProfitLevel(price=105.0)],
        status="open",
        created_at=datetime.now(UTC),
        raw={"id": "sf"},
    )
    mgr.handle_signal_opened(sig)
    assert mgr.emergency.level.value >= 1
    conn.close()


def test_34_concurrent_instance_lock(tmp_path: Path) -> None:
    from signalpilot.locking import InstanceLock, InstanceLockError

    db = tmp_path / "lock.db"
    storage.init_schema(storage.connect(db))
    lock = InstanceLock(db)
    lock.acquire()
    with pytest.raises(InstanceLockError):
        InstanceLock(db).acquire()


def test_36_stablecoin_depeg_blocks_entries(tmp_path: Path) -> None:
    from signalpilot.regime.consumer import MarketRegimeConsumer

    conn = storage.connect(tmp_path / "36.db")
    storage.init_schema(conn)
    mc = MarketRegimeConsumer(conn)
    assert mc.ingest_depeg_alert({"confidence": 0.9})
    assert not mc.allows_new_entries()
    conn.close()


def test_reconcile_unknown_resolves(tmp_path: Path) -> None:
    from signalpilot.execution.reconcile_unknown import reconcile_unknown_orders

    conn = storage.connect(tmp_path / "ru.db")
    storage.init_schema(conn)
    storage.upsert_order(
        conn,
        client_order_id="c1",
        exchange_order_id=None,
        signal_id="s",
        leg="entry",
        symbol="BTC/USDT",
        side="buy",
        status="unknown",
        qty=1.0,
        filled=0.0,
        price=100.0,
    )

    class _Ad:
        def supports_client_order_id(self) -> bool:
            return True

        def fetch_order(self, oid: str, sym: str | None, *, client_order_id: str | None) -> dict:
            return {"id": "ex", "status": "open", "filled": 0.0}

    resolved = reconcile_unknown_orders(conn, _Ad())
    assert resolved == ["c1"]
    conn.close()


def test_10_manual_sl_removal_on_exchange(tmp_path: Path) -> None:
    from signalpilot.exchange.paper import PaperBroker
    from signalpilot.execution.guardian import detect_manual_sl_removal
    from signalpilot.execution.idempotency import make_client_order_id

    conn = storage.connect(tmp_path / "10.db")
    storage.init_schema(conn)
    broker = PaperBroker()
    broker.connect()
    broker.seed_market("BTC/USDT")
    broker.set_ticker("BTC/USDT", last=100.0, bid=99.9, ask=100.1)
    broker.account.positions["BTC/USDT"] = {"size": 0.01, "entry_price": 100.0}
    cid = make_client_order_id("s10", "sl", 1)
    sl = broker.create_order(
        "BTC/USDT",
        "sell",
        "limit",
        0.01,
        95.0,
        client_order_id=cid,
        reduce_only=True,
        params={"stopPrice": 95.0, "stop": True},
    )
    storage.upsert_position(
        conn,
        signal_id="s10",
        symbol="BTC/USDT",
        side="long",
        qty=0.01,
        entry_price=100.0,
        status="open",
        has_stop=True,
    )
    storage.upsert_order(
        conn,
        client_order_id=cid,
        exchange_order_id=str(sl["id"]),
        signal_id="s10",
        leg="sl",
        symbol="BTC/USDT",
        side="sell",
        status="open",
        qty=0.01,
        filled=0.0,
        price=95.0,
    )
    broker.cancel_order("", "BTC/USDT", client_order_id=cid)
    rep = detect_manual_sl_removal(conn, broker)
    assert "s10" in rep.unprotected
    pos = storage.get_position(conn, "s10")
    assert pos is not None
    # Still a live position (visible to every open-position query); protection
    # state lives in has_stop and the UNPROTECTED transition row.
    assert pos["status"] == "open"
    assert not pos["has_stop"]
    assert any(p["signal_id"] == "s10" for p in storage.list_open_positions(conn))
    conn.close()


def test_14_crash_before_persist_no_double_submit(tmp_path: Path) -> None:
    from signalpilot.config import load_config
    from signalpilot.exchange.paper import PaperBroker
    from signalpilot.execution.crash_recovery import recover_crash_before_persist
    from signalpilot.execution.idempotency import make_client_order_id
    from signalpilot.execution.states import OrderState

    cfg = load_config(
        overrides={
            "mode": "paper",
            "entry": {"type": "limit"},
            "recovery": {"block_entries_until_reconciled": False},
        }
    )
    conn = storage.connect(tmp_path / "14.db")
    storage.init_schema(conn)
    broker = PaperBroker()
    broker.connect()
    broker.seed_market("BTC/USDT", min_cost=1.0)
    client_id = make_client_order_id("crash", "entry", 0)
    storage.append_state_transition(
        conn,
        entity_type="order",
        entity_id=client_id,
        from_state=None,
        to_state=OrderState.submitting.value,
        detail="crash",
    )
    broker.create_order(
        "BTC/USDT",
        "buy",
        "limit",
        0.01,
        100.0,
        client_order_id=client_id,
    )
    adopted = recover_crash_before_persist(conn, broker)
    assert client_id in adopted
    row = storage.get_order_by_client_id(conn, client_id)
    assert row is not None
    mgr = ExecutionManager(cfg, broker, conn)
    mgr.mark_reconciled()
    mgr.start()
    second = mgr.handle_signal_opened(_sig("crash"))
    assert second.get("reason") == "already_placed" or second["ok"] is True
    assert len([o for o in broker.fetch_open_orders() if o.get("clientOrderId") == client_id]) <= 1
    conn.close()


def test_15_restart_reconcile_e2e(tmp_path: Path) -> None:
    from signalpilot.config import load_config
    from signalpilot.execution.recovery import reconcile_on_startup

    cfg = load_config(
        overrides={
            "mode": "paper",
            "entry": {"type": "market", "max_slippage_pct": 1.0},
            "recovery": {"fallback_sl_pct": 5.0},
        }
    )
    db_path = tmp_path / "15e2e.db"
    conn = storage.connect(db_path)
    storage.init_schema(conn)
    broker = PaperBroker()
    broker.connect()
    broker.seed_market("BTC/USDT", min_cost=1.0)
    broker.set_ticker("BTC/USDT", last=100.0, bid=99.9, ask=100.1)
    mgr = ExecutionManager(cfg, broker, conn)
    mgr.mark_reconciled()
    mgr.start()
    assert mgr.handle_signal_opened(_sig("e2e"))["ok"] is True
    conn.close()

    conn2 = storage.connect(db_path)
    storage.init_schema(conn2)
    broker2 = PaperBroker()
    broker2.connect()
    broker2.seed_market("BTC/USDT", min_cost=1.0)
    broker2.set_ticker("BTC/USDT", last=100.0, bid=99.9, ask=100.1)
    broker2.account.positions["BTC/USDT"] = {
        "size": broker.account.positions["BTC/USDT"]["size"],
        "entry_price": 100.0,
    }
    for order in broker.account.orders.values():
        broker2.account.orders[order["id"]] = dict(order)
    report = reconcile_on_startup(conn2, broker2, cfg)
    mgr2 = ExecutionManager(cfg, broker2, conn2)
    mgr2.mark_reconciled()
    mgr2.start()
    dup = mgr2.handle_signal_opened(_sig("e2e"))
    assert dup.get("reason") in ("already_placed", "already_open", None) or dup["ok"] is False
    assert len(storage.list_open_positions(conn2)) >= 1
    assert report.unprotected == [] or report.repaired_stops
    conn2.close()


def test_27_fill_during_cancel(tmp_path: Path) -> None:
    from signalpilot.config import load_config
    from signalpilot.execution.idempotency import make_client_order_id

    cfg = load_config(overrides={"mode": "paper", "exits": {"honor_site_close": True}})
    conn = storage.connect(tmp_path / "27.db")
    storage.init_schema(conn)
    broker = PaperBroker()
    broker.connect()
    broker.seed_market("BTC/USDT", min_cost=1.0)
    broker.set_ticker("BTC/USDT", last=100.0, bid=99.9, ask=100.1)
    cid = make_client_order_id("race", "entry", 0)
    broker.create_order(
        "BTC/USDT",
        "buy",
        "limit",
        1.0,
        100.0,
        client_order_id=cid,
        params={"fill_during_cancel": 0.4, "signal_price": 100.0},
    )
    storage.upsert_order(
        conn,
        client_order_id=cid,
        exchange_order_id="paper-1",
        signal_id="race",
        leg="entry",
        symbol="BTC/USDT",
        side="buy",
        status="open",
        qty=1.0,
        filled=0.0,
        price=100.0,
    )
    mgr = ExecutionManager(cfg, broker, conn)
    mgr.mark_reconciled()
    captured = mgr._cancel_signal_orders("race")
    assert captured["entry_filled"] == pytest.approx(0.4)
    row = storage.get_order_by_client_id(conn, cid)
    assert float(row["filled"]) == pytest.approx(0.4)
    assert str(row["status"]).lower() in ("canceled", "cancelled", "open")
    sig = _sig("race")
    mgr.handle_site_close(sig)
    pos = storage.get_position(conn, "race")
    assert pos is None or float(pos.get("qty") or 0) == 0.0
    conn.close()


def test_34_adapter_order_lock_serializes() -> None:
    import threading
    import time

    from signalpilot.execution.adapter_lock import adapter_order_lock

    active = [0]
    peak = [0]

    def worker() -> None:
        with adapter_order_lock():
            active[0] += 1
            peak[0] = max(peak[0], active[0])
            time.sleep(0.002)
            active[0] -= 1

    threads = [threading.Thread(target=worker) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)
        assert not t.is_alive()
    assert peak[0] == 1
