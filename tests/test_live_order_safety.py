"""Live-order safety regressions (Dec 2026). Fake adapter only: no network calls."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from signalpilot.config import load_config
from signalpilot.execution.fill_monitor import FillMonitor
from signalpilot.execution.manager import ExecutionManager
from signalpilot.execution.protective_plan import plan_protective_orders
from signalpilot.exchange.adapter import MarketInfo
from signalpilot.risk.limits import OpenPosition
from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel
from signalpilot.storage import db as storage


class FakeAdapter:
    """Records every call; behaviour is scripted per test."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.orders: dict[str, dict[str, Any]] = {}
        self.position: dict[str, Any] | None = None
        self.fail_create = False
        self.fail_stop = False
        self.raise_fetch: BaseException | None = None
        self.open_orders: list[dict[str, Any]] = []

    def supports_client_order_id(self) -> bool:
        return True

    def load_markets(self) -> dict:
        return {}

    def fetch_order(self, oid: str, symbol: str | None = None, *, client_order_id: str | None = None):
        self.calls.append(("fetch_order", {"cid": client_order_id}))
        if self.raise_fetch is not None:
            raise self.raise_fetch
        return self.orders.get(client_order_id or "")

    def fetch_open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        self.calls.append(("fetch_open_orders", {"symbol": symbol}))
        return self.open_orders

    def fetch_position(self, symbol: str):
        self.calls.append(("fetch_position", {"symbol": symbol}))
        return self.position

    def create_order(self, symbol, side, order_type, amount, price=None, **kw):  # type: ignore[no-untyped-def]
        self.calls.append(("create_order", {"side": side, "amount": amount, **kw}))
        if self.fail_create:
            raise RuntimeError("venue down")
        return {"id": "x", "status": "closed", "filled": amount}

    def cancel_order(self, oid, symbol=None, **kw):  # type: ignore[no-untyped-def]
        self.calls.append(("cancel_order", {"cid": kw.get("client_order_id")}))
        return {}

    def place_protective_stop(self, symbol, side, amount, stop_price, **kw):  # type: ignore[no-untyped-def]
        self.calls.append(("stop", {"amount": amount, "price": stop_price, "cid": kw.get("client_order_id")}))
        if self.fail_stop:
            raise RuntimeError("stop rejected")
        return {"id": f"ex-{kw.get('client_order_id')}", "status": "open"}

    def place_take_profit(self, symbol, side, amount, price, **kw):  # type: ignore[no-untyped-def]
        self.calls.append(("tp", {"amount": amount, "price": price, "cid": kw.get("client_order_id")}))
        return {"id": f"ex-{kw.get('client_order_id')}", "status": "open"}

    def names(self) -> list[str]:
        return [c[0] for c in self.calls]


def _sig(sid: str = "s1", **kw: Any) -> NormalizedSignal:
    base: dict[str, Any] = {
        "id": sid, "symbol": "BTCUSDT", "side": "long", "entry": 100.0, "sl": 95.0,
        "initial_sl": 95.0, "tps": [TakeProfitLevel(price=105.0), TakeProfitLevel(price=110.0)],
        "status": "open", "created_at": datetime.now(UTC), "raw": {"id": sid},
    }
    base.update(kw)
    return NormalizedSignal(**base)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[ExecutionManager, FakeAdapter]:
    monkeypatch.chdir(tmp_path)
    cfg = load_config(overrides={
        "mode": "paper",
        "data_dir": str(tmp_path / "data"),
        "exchange": {"market_type": "usdt_swap"},
        "exits": {"honor_site_close": True},
        "recovery": {"block_entries_until_reconciled": False},
        "sl": {"move_to_breakeven_after_tp": 1},
    })
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    ad = FakeAdapter()
    mgr = ExecutionManager(cfg, ad, conn)
    mgr.start()
    return mgr, ad


def _open_position(mgr: ExecutionManager, sid: str = "s1", qty: float = 1.0) -> None:
    storage.upsert_position(mgr.conn, signal_id=sid, symbol="BTC/USDT", side="long", qty=qty,
                            entry_price=100.0, status="open", has_stop=True)
    for cid, leg, price in ((f"{sid}-sl", "sl", 95.0), (f"{sid}-tp1", "tp1", 105.0)):
        storage.upsert_order(mgr.conn, client_order_id=cid, exchange_order_id="e-" + cid, signal_id=sid,
                             leg=leg, symbol="BTC/USDT", side="sell", status="open", qty=qty, filled=0.0,
                             price=price)


def _queue(mgr: ExecutionManager, sig: NormalizedSignal) -> None:
    storage.enqueue_signal(mgr.conn, signal_id=sig.id, idempotency_key=f"k-{sig.id}",
                           payload_json=sig.model_dump_json())


# -- close path ------------------------------------------------------------------------

def test_failed_close_keeps_stop_and_tp_on_venue(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad = env
    _open_position(mgr)
    ad.fail_create = True
    res = mgr.handle_site_close(_sig(), force=True)
    assert res["ok"] is False and res["protection_kept"] is True
    assert "cancel_order" not in ad.names()  # SL/TP untouched
    legs = {o["leg"] for o in storage.list_open_orders(mgr.conn)}
    assert {"sl", "tp1"} <= legs


def test_successful_close_flattens_before_cancelling_protection(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad = env
    _open_position(mgr)
    res = mgr.handle_site_close(_sig(), force=True)
    assert res["ok"] is True
    names = ad.names()
    assert names.index("create_order") < names.index("cancel_order")
    assert not storage.list_open_orders(mgr.conn)


# -- reduce ------------------------------------------------------------------------------

def test_full_reduce_cancels_venue_protection(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad = env
    _open_position(mgr)
    res = mgr.handle_reduce(_sig(), reduce_pct=100.0)
    assert res["ok"] and res["remaining_qty"] == 0
    assert ad.names().count("cancel_order") == 2


def test_partial_reduce_shrinks_risk_by_position_fraction(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad = env
    _open_position(mgr, qty=1.0)
    # Book planned 2.0 but only 1.0 filled: closing half the position = half the risk.
    mgr.sizer.book.add(OpenPosition("s1", None, initial_qty=2.0, remaining_qty=2.0, initial_risk_usdt=10.0))
    mgr.handle_reduce(_sig(), reduce_pct=50.0)
    assert mgr.sizer.book.get("s1").open_risk_usdt == pytest.approx(5.0)
    assert "cancel_order" not in ad.names()


# -- stop sizing -------------------------------------------------------------------------

def test_stop_qty_never_rounds_below_position_on_reduce_only_venue() -> None:
    info = MarketInfo(symbol="X/USDT", base="X", quote="USDT", amount_step=1.0, price_step=0.01, min_amount=1.0)
    kw = dict(side="long", position_qty=2.4, entry_avg=100.0, stop_raw=95.0, tp_prices=[],
              info=info, tp_split="even", tp_custom=None)
    assert plan_protective_orders(**kw).stop.qty == 2.0  # old behaviour (spot)
    assert plan_protective_orders(**kw, stop_cover_full=True).stop.qty == 3.0


# -- late fills ---------------------------------------------------------------------------

def _resting_entry(mgr: ExecutionManager, sid: str = "s1", qty: float = 2.0) -> None:
    storage.upsert_order(mgr.conn, client_order_id=f"{sid}-entry", exchange_order_id="e1", signal_id=sid,
                         leg="entry", symbol="BTC/USDT", side="buy", status="open", qty=qty, filled=0.0,
                         price=100.0)


def test_late_full_fill_gets_stop_and_tps(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad = env
    _queue(mgr, _sig())
    _resting_entry(mgr)
    ad.orders["s1-entry"] = {"status": "closed", "filled": 2.0, "average": 100.0}
    rep = FillMonitor(mgr, interval_s=30).run_once()
    assert ("entry_fill", "s1") in rep["events"]
    stops = [c for c in ad.calls if c[0] == "stop"]
    assert len(stops) == 1 and stops[0][1]["amount"] == 2.0
    pos = storage.get_position(mgr.conn, "s1")
    assert pos["qty"] == 2.0 and pos["has_stop"]


def test_partial_then_more_fill_resizes_stop_without_gap(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad = env
    _queue(mgr, _sig())
    _resting_entry(mgr)
    mon = FillMonitor(mgr, interval_s=30)
    ad.orders["s1-entry"] = {"status": "open", "filled": 0.5, "average": 100.0}
    mon.run_once()
    ad.orders["s1-entry"] = {"status": "closed", "filled": 2.0, "average": 100.0}
    ad.calls.clear()
    mon.run_once()
    names = ad.names()
    # new full-size stop first, then the old stop is cancelled
    assert names.index("stop") < names.index("cancel_order")
    new_stop = next(c for c in ad.calls if c[0] == "stop")
    assert new_stop[1]["amount"] == 2.0 and new_stop[1]["cid"].endswith("sl1")
    assert storage.get_position(mgr.conn, "s1")["qty"] == 2.0


def test_entry_cancelled_on_venue_releases_risk(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad = env
    _resting_entry(mgr)
    mgr.sizer.book.add(OpenPosition("s1", None, 2.0, 2.0, 10.0))
    ad.orders["s1-entry"] = {"status": "closed", "filled": 0.0}  # KuCoin "done", no fill
    FillMonitor(mgr, interval_s=30).run_once()
    assert "s1" not in mgr.sizer.book
    assert not storage.list_open_orders(mgr.conn)


# -- SL / TP executions --------------------------------------------------------------------

def test_sl_executed_closes_locally_and_cancels_tps(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad = env
    _open_position(mgr)
    ad.orders["s1-sl"] = {"status": "closed", "filled": 1.0}
    ad.position = None  # flat on venue
    mon = FillMonitor(mgr, interval_s=30, max_lookups=10)
    rep = mon.run_once()
    assert ("closed_on_venue", "s1") in rep["events"]
    assert storage.get_position(mgr.conn, "s1")["status"] == "closed"
    assert not storage.list_open_orders(mgr.conn)


def test_tp1_fill_moves_stop_to_breakeven_on_venue_then_releases_risk(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad = env
    _open_position(mgr, qty=1.0)
    mgr.sizer.book.add(OpenPosition("s1", None, 1.0, 1.0, 5.0))
    ad.orders["s1-tp1"] = {"status": "closed", "filled": 0.5}
    ad.position = {"contracts": 0.5}
    FillMonitor(mgr, interval_s=30, max_lookups=10).run_once()
    stop = next(c for c in ad.calls if c[0] == "stop")
    assert stop[1]["price"] == pytest.approx(100.0) and stop[1]["amount"] == 0.5
    assert mgr.sizer.book.get("s1").breakeven is True
    assert storage.get_position(mgr.conn, "s1")["qty"] == 0.5


def test_breakeven_failure_keeps_old_stop_and_risk(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad = env
    _open_position(mgr, qty=1.0)
    mgr.sizer.book.add(OpenPosition("s1", None, 1.0, 1.0, 5.0))
    ad.orders["s1-tp1"] = {"status": "closed", "filled": 0.5}
    ad.position = {"contracts": 0.5}
    ad.fail_stop = True
    FillMonitor(mgr, interval_s=30, max_lookups=10).run_once()
    assert "cancel_order" not in ad.names()
    assert mgr.sizer.book.get("s1").breakeven is False


def test_lookup_error_or_empty_never_changes_state(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad = env
    _open_position(mgr)
    ad.raise_fetch = TimeoutError("slow")
    FillMonitor(mgr, interval_s=30, max_lookups=10).run_once()
    ad.raise_fetch = None
    FillMonitor(mgr, interval_s=30, max_lookups=10).run_once()  # orders unknown -> None
    pos = storage.get_position(mgr.conn, "s1")
    assert pos["status"] == "open" and pos["has_stop"]
    assert {"stop", "cancel_order", "create_order"}.isdisjoint(ad.names())


# -- API budget ------------------------------------------------------------------------------

def test_monitor_respects_lookup_budget_and_interval(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad = env
    for i in range(6):
        _resting_entry(mgr, sid=f"s{i}")
    now = [1000.0]
    mon = FillMonitor(mgr, interval_s=30, max_lookups=3, clock=lambda: now[0])
    mon.tick()
    assert ad.names().count("fetch_order") == 3
    now[0] += 5
    assert mon.tick() is None  # too soon: no API calls
    assert ad.names().count("fetch_order") == 3
    now[0] += 30
    mon.tick()
    looked = [c[1]["cid"] for c in ad.calls if c[0] == "fetch_order"]
    assert len(set(looked)) == 6  # rotation: second tick checks the other rows


def test_monitor_stops_tick_on_rate_limit(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad = env
    for i in range(3):
        _resting_entry(mgr, sid=f"s{i}")
    ad.raise_fetch = RuntimeError("KuCoin HTTP 429: Too Many Requests")
    rep = FillMonitor(mgr, interval_s=30, max_lookups=3).run_once()
    assert ad.names().count("fetch_order") == 1
    assert rep["events"][0][0] == "rate_limited"


# -- restart -----------------------------------------------------------------------------------

def test_risk_book_rehydrated_from_db(env) -> None:  # type: ignore[no-untyped-def]
    mgr, _ = env
    _open_position(mgr, qty=2.0)  # entry 100, SL row at 95
    _queue(mgr, _sig("s2", sl=90.0, initial_sl=90.0))
    _resting_entry(mgr, sid="s2", qty=1.0)
    assert mgr.rehydrate_risk_book() == 2
    assert mgr.sizer.book.get("s1").open_risk_usdt == pytest.approx(10.0)
    assert mgr.sizer.book.get("s2").open_risk_usdt == pytest.approx(10.0)
    assert mgr.rehydrate_risk_book() == 0  # idempotent


def test_legacy_enum_status_positions_stay_visible(env) -> None:  # type: ignore[no-untyped-def]
    mgr, _ = env
    storage.upsert_position(mgr.conn, signal_id="old", symbol="BTC/USDT", side="long", qty=1.0,
                            entry_price=100.0, status="UNPROTECTED", has_stop=False)
    assert any(p["signal_id"] == "old" for p in storage.list_open_positions(mgr.conn))
    assert storage.normalize_legacy_position_statuses(mgr.conn) == 1
    assert storage.get_position(mgr.conn, "old")["status"] == "open"


# -- unknown review / guardian repair ------------------------------------------------------------

def test_unknown_review_keeps_unknown_if_still_open_on_venue(env) -> None:  # type: ignore[no-untyped-def]
    from signalpilot.execution.reconcile_unknown import review_unknown_order

    mgr, ad = env
    storage.upsert_order(mgr.conn, client_order_id="u1", exchange_order_id="e-u1", signal_id="s9", leg="entry",
                         symbol="BTC/USDT", side="buy", status="unknown", qty=1.0, filled=0.0, price=100.0)
    ad.open_orders = [{"clientOrderId": "u1", "id": "e-u1"}]
    res = review_unknown_order(mgr.conn, ad, "u1")
    assert res["reason"] == "still_open_on_venue"
    assert storage.get_order_by_client_id(mgr.conn, "u1")["status"] == "unknown"


def test_guardian_repair_records_stop_with_unique_id(env) -> None:  # type: ignore[no-untyped-def]
    from signalpilot.execution.guardian import repair_stop_if_missing

    mgr, ad = env
    _open_position(mgr)
    for _ in range(2):
        assert repair_stop_if_missing(mgr.conn, ad, signal_id="s1", symbol="BTC/USDT", side="long",
                                      qty=1.0, stop_price=95.0)
    cids = [c[1]["cid"] for c in ad.calls if c[0] == "stop"]
    assert len(set(cids)) == 2
    assert all(storage.get_order_by_client_id(mgr.conn, c) for c in cids)


# -- rate limits (mocked HTTP only) ------------------------------------------------------------

def test_header_tickers_single_flight_and_failure_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    from signalpilot.gui import public_tickers as pt

    calls = {"n": 0}

    def fake_fetch():  # type: ignore[no-untyped-def]
        calls["n"] += 1
        return pt._empty(), pt._FAILURE_TTL

    monkeypatch.setattr(pt, "_fetch", fake_fetch)
    monkeypatch.setattr(pt, "_cache", None)
    for _ in range(20):
        pt.fetch_header_tickers()
        pt.fetch_header_tickers(force=True)  # force must not bypass a failure backoff
    assert calls["n"] == 1


def test_public_pool_is_paced() -> None:
    import time

    from signalpilot.exchange.kucoin_rate import KuCoinRateLimiter

    lim = KuCoinRateLimiter()
    t0 = time.monotonic()
    for _ in range(3):
        lim.acquire("public")
    assert time.monotonic() - t0 >= 0.6  # <= 3 req/s


def test_public_429_backs_off_without_retry() -> None:
    import time

    import httpx
    import respx

    from signalpilot.exchange.kucoin import KUCOIN_SPOT_URL, KuCoinAdapter

    with respx.mock:
        route = respx.get(f"{KUCOIN_SPOT_URL}/api/v1/market/allTickers").mock(
            return_value=httpx.Response(429, headers={"Retry-After": "7"}, json={"code": "429000"})
        )
        ad = KuCoinAdapter(api_key="k", api_secret="s", passphrase="p", mode="live", market_type="spot")
        ad.connect()
        with pytest.raises(Exception):
            ad._request("GET", "/api/v1/market/allTickers", private=False)
        assert route.call_count == 1
        assert ad._rate._paused_until["public"] > time.monotonic() + 5


def test_full_stop_plus_tp_ladder_is_not_a_mismatch(env) -> None:  # type: ignore[no-untyped-def]
    from signalpilot.execution.guardian import reconcile_fill_vs_protection

    mgr, _ = env
    _open_position(mgr, qty=1.0)  # SL 1.0 + TP 1.0
    assert reconcile_fill_vs_protection(mgr.conn, signal_id="s1", position_qty=1.0).qty_mismatch == []
    assert reconcile_fill_vs_protection(mgr.conn, signal_id="s1", position_qty=2.0).qty_mismatch == ["s1"]
