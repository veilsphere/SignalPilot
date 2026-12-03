"""Lifecycle reconciler (fake MTB + adapter)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from signalpilot.config import load_config
from signalpilot.execution.manager import ExecutionManager
from signalpilot.execution.reconciler import LifecycleReconciler
from signalpilot.notify.trade_alerts import TradeAlerts
from signalpilot.signals.models import NormalizedSignal, SignalListPage, TakeProfitLevel
from signalpilot.storage import db as storage


class FakeMtb:
    def __init__(self) -> None:
        self.pages: list[SignalListPage] = []
        self.fail = False

    def iter_signal_pages(self, **kw: Any) -> list[SignalListPage]:  # noqa: ARG002
        if self.fail:
            raise RuntimeError("mtb down")
        return self.pages


class FakeAdapter:
    def __init__(self) -> None:
        self.ticker_last = 100.0
        self.position: dict[str, Any] = {"contracts": 1.0, "side": "long"}
        self.entries: list[str] = []

    def load_markets(self) -> dict:
        return {}

    def fetch_ticker(self, symbol: str) -> dict[str, float]:  # noqa: ARG002
        return {"last": self.ticker_last}

    def fetch_position(self, symbol: str) -> dict[str, Any]:  # noqa: ARG002
        return self.position

    def create_order(self, *a: Any, **kw: Any) -> dict[str, Any]:
        self.entries.append(kw.get("client_order_id") or "x")
        return {"id": "1", "status": "open", "filled": 0.0}

    def set_leverage_and_margin(self, *a: Any, **kw: Any) -> None:
        pass

    def supports_client_order_id(self) -> bool:
        return True

    def fetch_balance_quote(self, q: str) -> float:  # noqa: ARG002
        return 10_000.0


def _sig(sid: str = "live1", **kw: Any) -> NormalizedSignal:
    base = {
        "id": sid,
        "symbol": "BTCUSDT",
        "side": "long",
        "entry": 100.0,
        "sl": 95.0,
        "tps": [TakeProfitLevel(price=105.0)],
        "status": "open",
        "channel": "live",
        "created_at": datetime.now(UTC),
        "raw": {"id": sid, "channel": "live"},
    }
    base.update(kw)
    return NormalizedSignal(**base)


@pytest.fixture
def stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    monkeypatch.chdir(tmp_path)
    conn = storage.connect(tmp_path / "d.db")
    storage.init_schema(conn)
    cfg = load_config(
        overrides={
            "mode": "paper",
            "data_dir": str(tmp_path / "data"),
            "exchange": {"market_type": "usdt_swap"},
            "recovery": {"block_entries_until_reconciled": False},
            "reconciler": {"enabled": True, "interval_seconds": 60, "reentry": True},
            "notifications": {"enabled": True, "trade_alerts": True},
        }
    )
    ad = FakeAdapter()
    mgr = ExecutionManager(cfg, ad, conn)
    mgr.start()
    sent: list[str] = []
    mgr.trade_alerts = TradeAlerts(lambda t: sent.append(t))
    mtb = FakeMtb()
    clock = {"t": 0.0}

    def _mono() -> float:
        return clock["t"]

    rec = LifecycleReconciler(mgr, client=mtb, interval_s=60.0, clock=_mono)
    rec._test_clock = clock  # type: ignore[attr-defined]
    return mgr, ad, mtb, rec, sent, conn, clock


def _advance(rec, clock) -> None:  # type: ignore[no-untyped-def]
    clock["t"] += 61.0


def test_reentry_when_near_and_not_locally_closed(stack) -> None:  # type: ignore[no-untyped-def]
    mgr, ad, mtb, rec, _sent, conn, clock = stack
    mtb.pages = [SignalListPage(items=[_sig()], raw_items=[], has_more=False)]
    _advance(rec, clock)
    rec.tick()
    rows = conn.execute(
        "SELECT detail FROM risk_audit WHERE action = ?", ("reconciler_reentry",)
    ).fetchall()
    assert rows or ad.entries


def test_operator_closed_never_reentered(stack) -> None:  # type: ignore[no-untyped-def]
    mgr, ad, mtb, rec, _sent, conn, clock = stack
    storage.upsert_processed(
        conn, signal_id="live1", status="open", raw_hash="h", symbol="BTCUSDT", side="long"
    )
    storage.mark_signal_locally_closed(conn, "live1")
    mtb.pages = [SignalListPage(items=[_sig()], raw_items=[], has_more=False)]
    before = len(ad.entries)
    _advance(rec, clock)
    rec.tick()
    assert len(ad.entries) == before


def test_mtb_walk_failure_takes_no_action(stack) -> None:  # type: ignore[no-untyped-def]
    mgr, ad, mtb, rec, sent, _conn, clock = stack
    mtb.fail = True
    for _ in range(3):
        _advance(rec, clock)
        rec.tick()
    assert len(ad.entries) == 0
    assert any("MyTraderBot" in t or "unreachable" in t for t in sent)


def test_venue_mismatch_alerts_without_close(stack) -> None:  # type: ignore[no-untyped-def]
    mgr, ad, mtb, rec, sent, conn, clock = stack
    storage.upsert_position(
        conn,
        signal_id="p1",
        symbol="BTC/USDT",
        side="long",
        qty=2.0,
        entry_price=100.0,
        status="open",
        has_stop=True,
    )
    ad.position = {"contracts": 0.0, "side": "long"}
    mtb.pages = [SignalListPage(items=[], raw_items=[], has_more=False)]
    _advance(rec, clock)
    rec.tick()
    assert len(ad.entries) == 0
    assert any("mismatch" in t.lower() or "flat" in t.lower() for t in sent)


def test_missed_signal_skipped_when_entry_skip_already_alerted(stack) -> None:  # type: ignore[no-untyped-def]
    from signalpilot.notify.telegram_outbox import TelegramOutbox, outbox_db_path
    from signalpilot.notify.trade_alerts import TradeAlerts

    mgr, ad, mtb, rec, sent, conn, clock = stack
    outbox = TelegramOutbox(outbox_db_path(Path(mgr.config.data_dir)))
    outbox.record_alert_key("entry_skipped|live1|too_old", "entry_skipped")
    mgr.trade_alerts = TradeAlerts(sent.append, lang=lambda: "en", outbox=outbox)
    mtb.pages = [SignalListPage(items=[_sig()], raw_items=[], has_more=False)]
    _advance(rec, clock)
    rec.tick()
    assert sent == []


def test_near_entry_wait_does_not_raise_missed_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Price-not-near is an entry skip/wait — reconciler must not call it a miss."""
    monkeypatch.chdir(tmp_path)
    conn = storage.connect(tmp_path / "near.db")
    storage.init_schema(conn)
    cfg = load_config(
        overrides={
            "mode": "paper",
            "data_dir": str(tmp_path / "data"),
            "signals": {"follow_api": True},
            "entry": {"max_slippage_pct": 0.15, "max_adverse_r": 0.10},
            "recovery": {"block_entries_until_reconciled": False},
            "reconciler": {"enabled": True, "interval_seconds": 60, "reentry": True},
            "notifications": {"enabled": True, "trade_alerts": True},
        }
    )
    ad = FakeAdapter()
    ad.ticker_last = 103.0  # adverse ~3% with R=5% → not near, not past TP1
    mgr = ExecutionManager(cfg, ad, conn)
    mgr.start()
    mgr.mark_reconciled()
    sent: list[str] = []
    mgr.trade_alerts = TradeAlerts(lambda t: sent.append(t), lang=lambda: "en")
    mtb = FakeMtb()
    mtb.pages = [
        SignalListPage(
            items=[_sig(tps=[TakeProfitLevel(price=150.0)])],
            raw_items=[],
            has_more=False,
        )
    ]
    clock = {"t": 0.0}
    rec = LifecycleReconciler(mgr, client=mtb, interval_s=60.0, clock=lambda: clock["t"])
    clock["t"] += 61.0
    rec.tick()
    assert ad.entries == []
    assert not any("missed" in t.lower() for t in sent)


def test_orphan_sweep_cancels_prefixed_reduce_only_on_flat_symbol(stack) -> None:  # type: ignore[no-untyped-def]
    from signalpilot.execution.idempotency import make_client_order_id
    from signalpilot.storage import db as storage

    mgr, ad, mtb, rec, sent, conn, clock = stack
    sid = "orph1"
    cid = make_client_order_id(sid, "sl", 0)
    storage.upsert_order(
        conn,
        client_order_id=cid,
        exchange_order_id="ex-sl",
        signal_id=sid,
        leg="sl",
        symbol="BTC/USDT",
        side="sell",
        status="cancelled",
        qty=1.0,
        filled=0.0,
        price=95.0,
    )
    storage.upsert_processed(
        conn, signal_id=sid, status="closed", raw_hash="h", symbol="BTCUSDT", side="long"
    )

    cancel_calls: list[str] = []

    def cancel_order(oid, symbol=None, **kw):  # type: ignore[no-untyped-def]
        cancel_calls.append(str(kw.get("client_order_id") or oid))
        return {}

    ad.position = {"contracts": 0.0}
    ad.cancel_order = cancel_order  # type: ignore[method-assign]
    ad._fetch_open_stop_orders = lambda symbol=None: [  # type: ignore[attr-defined]
        {
            "id": "ex-sl",
            "clientOid": cid,
            "symbol": "XBTUSDTM",
            "reduceOnly": True,
            "status": "Untriggered",
        }
    ]
    ad.fetch_open_orders = lambda symbol=None: []  # type: ignore[method-assign]

    mtb.pages = [SignalListPage(items=[], raw_items=[], has_more=False)]
    _advance(rec, clock)
    rec.tick()
    assert cancel_calls == [cid]
    assert any("orphan" in t.lower() or cid in t for t in sent)