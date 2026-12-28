"""B1/B2/B3 fill-monitor regressions (fake adapter only)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from signalpilot.config import load_config
from signalpilot.execution.fill_monitor import FillMonitor
from signalpilot.execution.manager import ExecutionManager
from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel
from signalpilot.storage import db as storage


class FakeAdapter:
    def __init__(self, orders: dict[str, dict[str, Any]] | None = None) -> None:
        self.orders = dict(orders or {})
        self.position: dict[str, Any] | None = {"contracts": 0.0}
        self.calls: list[str] = []

    def supports_client_order_id(self) -> bool:
        return True

    def fetch_order(
        self, oid: str, symbol: str | None = None, *, client_order_id: str | None = None
    ):
        self.calls.append(f"fetch:{client_order_id}")
        return self.orders.get(client_order_id or "")

    def fetch_position(self, symbol: str):
        return self.position

    def fetch_open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        return []

    def cancel_order(self, oid, symbol=None, **kw):  # type: ignore[no-untyped-def]
        cid = kw.get("client_order_id")
        self.calls.append(f"cancel:{cid}")
        if cid and cid in self.orders:
            prev = dict(self.orders[cid])
            prev["status"] = "cancelled"
            self.orders[cid] = prev
        return {}


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    cfg = load_config(
        overrides={
            "mode": "paper",
            "data_dir": str(tmp_path / "data"),
            "exchange": {"market_type": "usdt_swap"},
            "recovery": {"block_entries_until_reconciled": False},
            "entry": {"unfilled_timeout_seconds": 60},
        }
    )
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    payload = NormalizedSignal(
        id="e0a5d925",
        symbol="RAYUSDT",
        side="short",
        entry=1.28,
        sl=1.35,
        tps=[TakeProfitLevel(price=1.2686)],
        status="open",
        created_at=datetime.now(UTC),
        raw={"id": "e0a5d925"},
    )
    now = datetime.now(UTC).isoformat()
    conn.execute(
        "INSERT INTO signal_queue "
        "(signal_id, idempotency_key, payload_json, status, received_at, updated_at) "
        "VALUES (?, ?, ?, 'done', ?, ?)",
        (payload.id, payload.id, payload.model_dump_json(), now, now),
    )
    conn.commit()
    ad = FakeAdapter(
        {
            "e0a5d925-sl": {"status": "done", "filled": 0.0},
            "e0a5d925-tp1": {"status": "done", "filled": 1.0, "average": 1.2686},
        }
    )
    mgr = ExecutionManager(cfg, ad, conn)
    mgr.start()
    mon = FillMonitor(mgr, interval_s=10, max_lookups=10)
    return mgr, ad, mon, conn


def test_ray_sl_gone_tp1_filled_labels_via_tp1_not_sl(env) -> None:
    mgr, ad, mon, conn = env
    sid = "e0a5d925"
    storage.upsert_position(
        conn,
        signal_id=sid,
        symbol="RAY/USDT",
        side="short",
        qty=1.0,
        entry_price=1.28,
        status="open",
        has_stop=True,
    )
    for cid, leg, px in (("e0a5d925-sl", "sl", 1.35), ("e0a5d925-tp1", "tp1", 1.2686)):
        storage.upsert_order(
            conn,
            client_order_id=cid,
            exchange_order_id="ex-" + cid,
            signal_id=sid,
            leg=leg,
            symbol="RAY/USDT",
            side="buy",
            status="open",
            qty=1.0,
            filled=0.0,
            price=px,
        )

    tp_called: list[int] = []
    orig = mgr.on_tp_executed

    def hook(s: str, idx: int, *, filled_qty: float, position_qty_before: float):
        tp_called.append(idx)
        return orig(s, idx, filled_qty=filled_qty, position_qty_before=position_qty_before)

    mgr.on_tp_executed = hook  # type: ignore[method-assign]

    mon.run_once()
    audits = [
        r[1]
        for r in conn.execute(
            "SELECT action, detail FROM risk_audit WHERE action = 'venue_flat'"
        ).fetchall()
    ]
    assert any("via=tp1" in str(d) for d in audits)
    assert not any("via=sl" in str(d) for d in audits)
    assert tp_called == [1]
    tp_row = storage.get_order_by_client_id(conn, "e0a5d925-tp1")
    assert tp_row is not None
    assert float(tp_row["filled"]) == 1.0
    assert str(tp_row["status"]).lower() == "closed"


def test_cancel_unfilled_entry_marks_cancelled_not_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    cfg = load_config(
        overrides={
            "mode": "paper",
            "data_dir": str(tmp_path / "data"),
            "recovery": {"block_entries_until_reconciled": False},
        }
    )
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    ad = FakeAdapter({"eadd0b83-entry0": {"status": "done", "filled": 0.0}})
    mgr = ExecutionManager(cfg, ad, conn)
    mgr.start()
    sid = "eadd0b83"
    storage.upsert_order(
        conn,
        client_order_id="eadd0b83-entry0",
        exchange_order_id="ex-entry",
        signal_id=sid,
        leg="entry",
        symbol="LTC/USDT",
        side="buy",
        status="open",
        qty=1.0,
        filled=0.0,
        price=80.0,
    )
    mgr._cancel_signal_orders(sid, legs="entry")
    row = storage.get_order_by_client_id(conn, "eadd0b83-entry0")
    assert row is not None
    assert row["status"] == "cancelled"
    assert float(row["filled"]) == 0.0


def test_entry_expired_cancels_resting_unfilled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    cfg = load_config(
        overrides={
            "mode": "paper",
            "data_dir": str(tmp_path / "data"),
            "recovery": {"block_entries_until_reconciled": False},
            "entry": {"unfilled_timeout_seconds": 30},
        }
    )
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    ad = FakeAdapter({"old-entry": {"status": "open", "filled": 0.0}})
    mgr = ExecutionManager(cfg, ad, conn)
    mgr.start()
    sid = "92861dfb"
    old = (datetime.now(UTC) - timedelta(seconds=120)).isoformat()
    conn.execute(
        """
        INSERT INTO orders (
            client_order_id, exchange_order_id, signal_id, leg, symbol, side,
            status, qty, filled, price, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "old-entry",
            "ex-old",
            sid,
            "entry",
            "NEAR/USDT",
            "buy",
            "open",
            1.0,
            0.0,
            2.0,
            old,
            old,
        ),
    )
    conn.commit()
    from signalpilot.risk.limits import OpenPosition

    mgr.sizer.book.add(
        OpenPosition(
            signal_id=sid,
            strategy_id=None,
            initial_qty=1.0,
            remaining_qty=1.0,
            initial_risk_usdt=1.0,
        )
    )
    FillMonitor(mgr, interval_s=10, max_lookups=5).run_once()
    row = storage.get_order_by_client_id(conn, "old-entry")
    assert row is not None
    assert row["status"] == "cancelled"
    audits = [r[0] for r in conn.execute("SELECT action FROM risk_audit").fetchall()]
    assert "entry_expired" in audits
    assert sid not in mgr.sizer.book
