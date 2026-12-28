"""MYT-40: auto breakeven protect + traded-through entry requote."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from signalpilot.config import load_config
from signalpilot.exchange.adapter import MarketInfo
from signalpilot.execution import pilot_myt40 as p40
from signalpilot.execution.manager import ExecutionManager
from signalpilot.execution.near_entry import limit_traded_through
from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel
from signalpilot.storage import db as storage


def test_limit_traded_through_short_and_long() -> None:
    assert limit_traded_through("short", 0.1059, 0.1044) is True
    assert limit_traded_through("short", 0.1059, 0.106) is False
    assert limit_traded_through("long", 100.0, 100.5) is True
    assert limit_traded_through("long", 100.0, 99.5) is False


def test_unrealized_profit_r() -> None:
    assert p40.unrealized_profit_r(
        side="short", entry=100.0, mark=95.0, initial_sl=110.0
    ) == pytest.approx(0.5)
    assert p40.unrealized_profit_r(
        side="long", entry=100.0, mark=105.0, initial_sl=90.0
    ) == pytest.approx(0.5)
    assert p40.unrealized_profit_r(
        side="long", entry=100.0, mark=99.0, initial_sl=90.0
    ) == pytest.approx(-0.1)


_SYM = "BTC/USDT:USDT"
_INFO = MarketInfo(
    symbol=_SYM,
    base="BTC",
    quote="USDT",
    price_step=0.01,
    amount_step=0.001,
    min_amount=0.001,
)


class _Adapter:
    def __init__(self, mark: float) -> None:
        self.mark = mark
        self.orders: dict[str, dict[str, Any]] = {}
        self.calls: list[str] = []

    def supports_client_order_id(self) -> bool:
        return True

    def load_markets(self) -> dict[str, Any]:
        return {_SYM: _INFO}

    def fetch_ticker(self, symbol: str) -> dict[str, float]:
        return {"last": self.mark, "mark": self.mark}

    def fetch_order(
        self, oid: str, symbol: str | None = None, *, client_order_id: str | None = None
    ):
        return self.orders.get(client_order_id or "")

    def fetch_position(self, symbol: str):
        return {"contracts": 1.0, "size": 1.0}

    def create_order(self, symbol, side, order_type, amount, price=None, **kw):  # type: ignore[no-untyped-def]
        cid = kw.get("client_order_id") or "x"
        self.calls.append("create")
        self.orders[cid] = {
            "id": f"ex-{cid}",
            "status": "open",
            "filled": 0.0,
            "price": price,
            "clientOrderId": cid,
        }
        return self.orders[cid]

    def cancel_order(self, oid, symbol=None, **kw):  # type: ignore[no-untyped-def]
        cid = kw.get("client_order_id")
        if cid and cid in self.orders:
            self.orders[cid]["status"] = "cancelled"
        self.calls.append("cancel")
        return {}

    def place_protective_stop(self, symbol, side, amount, stop_price, **kw):  # type: ignore[no-untyped-def]
        cid = kw.get("client_order_id") or "sl"
        self.calls.append("stop")
        self.orders[cid] = {
            "id": f"ex-{cid}",
            "status": "open",
            "price": stop_price,
            "clientOrderId": cid,
        }
        return self.orders[cid]

    def set_leverage_and_margin(self, *a, **k):  # type: ignore[no-untyped-def]
        return None


def _cfg(tmp: Path, **extra: Any):
    overrides: dict[str, Any] = {
        "mode": "paper",
        "data_dir": str(tmp / "data"),
        "exchange": {"market_type": "usdt_swap"},
        "recovery": {"block_entries_until_reconciled": False},
        "sl": {
            "auto_be_protect_enabled": True,
            "auto_be_protect_at_r": 0.5,
            "move_to_breakeven_after_tp": 0,
        },
        "entry": {"requote_traded_through_enabled": True, "type": "limit"},
    }
    overrides.update(extra)
    return load_config(overrides=overrides)


def _short_sig(sid: str = "s1") -> NormalizedSignal:
    return NormalizedSignal(
        id=sid,
        symbol="BTCUSDT",
        side="short",
        entry=100.0,
        sl=110.0,
        initial_sl=110.0,
        status="open",
        tps=[TakeProfitLevel(price=90.0)],
        created_at=datetime.now(UTC),
        raw={"id": sid},
    )


@pytest.fixture
def mgr_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    return tmp_path, conn


def test_auto_be_protect_moves_stop_once(mgr_env, monkeypatch: pytest.MonkeyPatch) -> None:
    tmp_path, conn = mgr_env
    ad = _Adapter(mark=95.0)  # 0.5R on short 100/110
    cfg = _cfg(tmp_path)
    mgr = ExecutionManager(cfg, ad, conn)
    mgr.start()
    sig = _short_sig()
    storage.ensure_signal_payload(conn, sig)
    storage.upsert_position(
        conn,
        signal_id="s1",
        symbol=_SYM,
        side="short",
        qty=1.0,
        entry_price=100.0,
        status="open",
        has_stop=True,
    )
    storage.upsert_order(
        conn,
        client_order_id="mtbs1sl0",
        exchange_order_id="e-sl",
        signal_id="s1",
        leg="sl",
        symbol=_SYM,
        side="buy",
        status="open",
        qty=1.0,
        filled=0.0,
        price=110.0,
    )
    ad.orders["mtbs1sl0"] = {"id": "e-sl", "status": "open", "filled": 0.0, "price": 110.0}
    monkeypatch.setattr(mgr, "_verify_stop_live", lambda *a, **k: True)
    monkeypatch.setattr(mgr, "_cancel_stops_verified", lambda *a, **k: True)

    ev = mgr.pilot_myt40_tick()
    assert ("auto_be_protect", "s1") in ev
    ev2 = mgr.pilot_myt40_tick()
    assert ("auto_be_protect", "s1") not in ev2
    prices = [
        float(r[0])
        for r in conn.execute(
            "SELECT price FROM orders WHERE signal_id='s1' AND leg='sl' AND status='open'"
        )
    ]
    assert any(abs(p - 100.0) < 1e-9 for p in prices)


def test_entry_requote_traded_through(mgr_env) -> None:
    tmp_path, conn = mgr_env
    ad = _Adapter(mark=99.5)
    cfg = _cfg(tmp_path)
    mgr = ExecutionManager(cfg, ad, conn)
    mgr.start()
    sig = NormalizedSignal(
        id="arb1",
        symbol="BTCUSDT",
        side="short",
        entry=100.0,
        sl=105.0,
        initial_sl=105.0,
        status="open",
        tps=[TakeProfitLevel(price=90.0)],
        created_at=datetime.now(UTC),
        raw={"id": "arb1"},
    )
    storage.ensure_signal_payload(conn, sig)
    storage.upsert_order(
        conn,
        client_order_id="mtbarb1entry0",
        exchange_order_id="e-ent",
        signal_id="arb1",
        leg="entry",
        symbol=_SYM,
        side="sell",
        status="open",
        qty=100.0,
        filled=0.0,
        price=100.0,
    )
    ad.orders["mtbarb1entry0"] = {"id": "e-ent", "status": "open", "filled": 0.0, "price": 100.0}
    ev = mgr.pilot_myt40_tick()
    assert ("entry_requoted", "arb1") in ev
    assert ad.calls.count("cancel") == 1
    assert ad.calls.count("create") == 1


def test_entry_requote_rate_limited(mgr_env) -> None:
    tmp_path, conn = mgr_env
    ad = _Adapter(mark=99.5)
    cfg = _cfg(tmp_path)
    mgr = ExecutionManager(cfg, ad, conn)
    mgr.start()
    sig = NormalizedSignal(
        id="arb1",
        symbol="BTCUSDT",
        side="short",
        entry=100.0,
        sl=105.0,
        initial_sl=105.0,
        status="open",
        tps=[TakeProfitLevel(price=90.0)],
        created_at=datetime.now(UTC),
        raw={"id": "arb1"},
    )
    storage.ensure_signal_payload(conn, sig)
    storage.upsert_order(
        conn,
        client_order_id="mtbarb1entry0",
        exchange_order_id="e-ent",
        signal_id="arb1",
        leg="entry",
        symbol=_SYM,
        side="sell",
        status="open",
        qty=100.0,
        filled=0.0,
        price=100.0,
    )
    recent = datetime.now(UTC) - timedelta(seconds=30)
    conn.execute(
        "INSERT INTO risk_audit (action, detail, created_at) VALUES (?, ?, ?)",
        (p40.ENTRY_REQUOTE_AUDIT, "signal=arb1 old=0.1059 new=0.1044", recent.isoformat()),
    )
    conn.commit()
    assert mgr.pilot_myt40_tick() == []
    assert "cancel" not in ad.calls


def test_requote_blocked_past_tp1(mgr_env) -> None:
    tmp_path, conn = mgr_env
    ad = _Adapter(mark=89.0)
    cfg = _cfg(tmp_path)
    mgr = ExecutionManager(cfg, ad, conn)
    mgr.start()
    sig = NormalizedSignal(
        id="arb1",
        symbol="BTCUSDT",
        side="short",
        entry=100.0,
        sl=105.0,
        initial_sl=105.0,
        status="open",
        tps=[TakeProfitLevel(price=90.0)],
        created_at=datetime.now(UTC),
        raw={"id": "arb1"},
    )
    storage.ensure_signal_payload(conn, sig)
    storage.upsert_order(
        conn,
        client_order_id="mtbarb1entry0",
        exchange_order_id="e-ent",
        signal_id="arb1",
        leg="entry",
        symbol=_SYM,
        side="sell",
        status="open",
        qty=100.0,
        filled=0.0,
        price=100.0,
    )
    assert mgr.pilot_myt40_tick() == []
