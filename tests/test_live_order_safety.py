"""Live-order safety regressions (Dec 2026). Fake adapter only: no network calls."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from signalpilot.config import load_config
from signalpilot.exchange.adapter import MarketInfo
from signalpilot.execution.fill_monitor import FillMonitor
from signalpilot.execution.manager import ExecutionManager
from signalpilot.execution.protective_plan import plan_protective_orders, plan_tp_resize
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
        self.markets: dict[str, Any] = {}
        self.fail_tp_after: int | None = None
        self._tp_n = 0

    def supports_client_order_id(self) -> bool:
        return True

    def load_markets(self) -> dict:
        return self.markets

    def fetch_order(
        self, oid: str, symbol: str | None = None, *, client_order_id: str | None = None
    ):
        self.calls.append(("fetch_order", {"cid": client_order_id}))
        if self.raise_fetch is not None:
            raise self.raise_fetch
        found = self.orders.get(client_order_id or "")
        if found is None and oid:
            found = self.orders.get(oid)
        return found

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
        cid = kw.get("client_order_id")
        self.calls.append(("cancel_order", {"cid": cid}))
        key = str(cid or oid or "")
        if key and key in self.orders:
            self.orders[key] = {**self.orders[key], "status": "cancelled"}
        return {}

    def place_protective_stop(self, symbol, side, amount, stop_price, **kw):  # type: ignore[no-untyped-def]
        cid = kw.get("client_order_id")
        self.calls.append(("stop", {"amount": amount, "price": stop_price, "cid": cid}))
        if self.fail_stop:
            raise RuntimeError("stop rejected")
        ack = {"id": f"ex-{cid}", "status": "open", "clientOrderId": cid}
        if cid:
            self.orders[str(cid)] = ack
        return ack

    def place_take_profit(self, symbol, side, amount, price, **kw):  # type: ignore[no-untyped-def]
        cid = kw.get("client_order_id")
        self.calls.append(("tp", {"amount": amount, "price": price, "cid": cid}))
        self._tp_n += 1
        if self.fail_tp_after is not None and self._tp_n > self.fail_tp_after:
            raise RuntimeError("tp rejected")
        ack = {"id": f"ex-{cid}", "status": "open", "clientOrderId": cid}
        if cid:
            self.orders[str(cid)] = ack
        return ack

    def names(self) -> list[str]:
        return [c[0] for c in self.calls]


def _sig(sid: str = "s1", **kw: Any) -> NormalizedSignal:
    base: dict[str, Any] = {
        "id": sid,
        "symbol": "BTCUSDT",
        "side": "long",
        "entry": 100.0,
        "sl": 95.0,
        "initial_sl": 95.0,
        "tps": [TakeProfitLevel(price=105.0), TakeProfitLevel(price=110.0)],
        "status": "open",
        "created_at": datetime.now(UTC),
        "raw": {"id": sid},
    }
    base.update(kw)
    return NormalizedSignal(**base)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[ExecutionManager, FakeAdapter]:
    monkeypatch.chdir(tmp_path)
    cfg = load_config(
        overrides={
            "mode": "paper",
            "data_dir": str(tmp_path / "data"),
            "exchange": {"market_type": "usdt_swap"},
            "exits": {"honor_site_close": True},
            "recovery": {"block_entries_until_reconciled": False},
            "sl": {"move_to_breakeven_after_tp": 1},
        }
    )
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    ad = FakeAdapter()
    mgr = ExecutionManager(cfg, ad, conn)
    mgr.start()
    return mgr, ad


def _open_position(mgr: ExecutionManager, sid: str = "s1", qty: float = 1.0) -> None:
    storage.upsert_position(
        mgr.conn,
        signal_id=sid,
        symbol="BTC/USDT",
        side="long",
        qty=qty,
        entry_price=100.0,
        status="open",
        has_stop=True,
    )
    for cid, leg, price in ((f"{sid}-sl", "sl", 95.0), (f"{sid}-tp1", "tp1", 105.0)):
        storage.upsert_order(
            mgr.conn,
            client_order_id=cid,
            exchange_order_id="e-" + cid,
            signal_id=sid,
            leg=leg,
            symbol="BTC/USDT",
            side="sell",
            status="open",
            qty=qty,
            filled=0.0,
            price=price,
        )


def _queue(mgr: ExecutionManager, sig: NormalizedSignal) -> None:
    storage.enqueue_signal(
        mgr.conn,
        signal_id=sig.id,
        idempotency_key=f"k-{sig.id}",
        payload_json=sig.model_dump_json(),
    )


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
    mgr.sizer.book.add(
        OpenPosition("s1", None, initial_qty=2.0, remaining_qty=2.0, initial_risk_usdt=10.0)
    )
    mgr.handle_reduce(_sig(), reduce_pct=50.0)
    assert mgr.sizer.book.get("s1").open_risk_usdt == pytest.approx(5.0)


# -- stop sizing -------------------------------------------------------------------------


def test_stop_qty_never_rounds_below_position_on_reduce_only_venue() -> None:
    info = MarketInfo(
        symbol="X/USDT", base="X", quote="USDT", amount_step=1.0, price_step=0.01, min_amount=1.0
    )
    kw = dict(
        side="long",
        position_qty=2.4,
        entry_avg=100.0,
        stop_raw=95.0,
        tp_prices=[],
        info=info,
        tp_split="even",
        tp_custom=None,
    )
    assert plan_protective_orders(**kw).stop.qty == 2.0  # old behaviour (spot)
    assert plan_protective_orders(**kw, stop_cover_full=True).stop.qty == 3.0


# -- late fills ---------------------------------------------------------------------------


def _resting_entry(mgr: ExecutionManager, sid: str = "s1", qty: float = 2.0) -> None:
    storage.upsert_order(
        mgr.conn,
        client_order_id=f"{sid}-entry",
        exchange_order_id="e1",
        signal_id=sid,
        leg="entry",
        symbol="BTC/USDT",
        side="buy",
        status="open",
        qty=qty,
        filled=0.0,
        price=100.0,
    )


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


def test_late_fill_without_poller_queue_protects_when_payload_archived(env) -> None:  # type: ignore[no-untyped-def]
    """Reconcile re-entry places limits without poller enqueue; payload must still be durable."""
    mgr, ad = env
    storage.ensure_signal_payload(mgr.conn, _sig())
    _resting_entry(mgr)
    ad.orders["s1-entry"] = {"status": "closed", "filled": 2.0, "average": 100.0}
    rep = FillMonitor(mgr, interval_s=30).run_once()
    assert ("entry_fill", "s1") in rep["events"]
    stops = [c for c in ad.calls if c[0] == "stop"]
    assert len(stops) == 1
    assert storage.get_position(mgr.conn, "s1")["has_stop"]


def test_repair_unprotected_open_position_places_stop(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad = env
    storage.ensure_signal_payload(mgr.conn, _sig())
    storage.upsert_position(
        mgr.conn,
        signal_id="s1",
        symbol="BTC/USDT",
        side="long",
        qty=2.0,
        entry_price=100.0,
        status="open",
        has_stop=False,
    )
    r = mgr.protect_entry_fill("s1", "BTC/USDT", 2.0, 100.0)
    assert r["ok"] is True
    assert storage.get_position(mgr.conn, "s1")["has_stop"]
    assert any(c[0] == "stop" for c in ad.calls)


def test_late_fill_without_payload_triggers_unprotected_emergency(env) -> None:  # type: ignore[no-untyped-def]
    from signalpilot.emergency.engine import EmergencyLevel

    mgr, ad = env
    _resting_entry(mgr)
    ad.orders["s1-entry"] = {"status": "closed", "filled": 2.0, "average": 100.0}
    FillMonitor(mgr, interval_s=30).run_once()
    assert mgr.emergency.level == EmergencyLevel.level_1
    assert not storage.get_position(mgr.conn, "s1")["has_stop"]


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


def test_tp_full_close_does_not_place_breakeven_stop(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad = env
    _open_position(mgr, qty=1.0)
    mgr.sizer.book.add(OpenPosition("s1", None, 1.0, 1.0, 5.0))
    ad.orders["s1-tp1"] = {"status": "closed", "filled": 1.0}
    ad.position = None
    FillMonitor(mgr, interval_s=30, max_lookups=10).run_once()
    assert "stop" not in ad.names()
    assert storage.get_position(mgr.conn, "s1")["status"] == "closed"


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
    # Rehydrate credits adverse stop distance plus modeled round-trip costs
    # (fee 0.1% * 2 + slippage 0.05% = 0.25% of notional).
    fee = 0.0025
    assert mgr.sizer.book.get("s1").open_risk_usdt == pytest.approx(10.0 + 100.0 * 2.0 * fee)
    assert mgr.sizer.book.get("s2").open_risk_usdt == pytest.approx(10.0 + 100.0 * 1.0 * fee)
    assert mgr.rehydrate_risk_book() == 0  # idempotent


def test_legacy_enum_status_positions_stay_visible(env) -> None:  # type: ignore[no-untyped-def]
    mgr, _ = env
    storage.upsert_position(
        mgr.conn,
        signal_id="old",
        symbol="BTC/USDT",
        side="long",
        qty=1.0,
        entry_price=100.0,
        status="UNPROTECTED",
        has_stop=False,
    )
    assert any(p["signal_id"] == "old" for p in storage.list_open_positions(mgr.conn))
    assert storage.normalize_legacy_position_statuses(mgr.conn) == 1
    assert storage.get_position(mgr.conn, "old")["status"] == "open"


# -- unknown review / guardian repair ------------------------------------------------------------


def test_unknown_review_keeps_unknown_if_still_open_on_venue(env) -> None:  # type: ignore[no-untyped-def]
    from signalpilot.execution.reconcile_unknown import review_unknown_order

    mgr, ad = env
    storage.upsert_order(
        mgr.conn,
        client_order_id="u1",
        exchange_order_id="e-u1",
        signal_id="s9",
        leg="entry",
        symbol="BTC/USDT",
        side="buy",
        status="unknown",
        qty=1.0,
        filled=0.0,
        price=100.0,
    )
    ad.open_orders = [{"clientOrderId": "u1", "id": "e-u1"}]
    res = review_unknown_order(mgr.conn, ad, "u1")
    assert res["reason"] == "still_open_on_venue"
    assert storage.get_order_by_client_id(mgr.conn, "u1")["status"] == "unknown"


def test_guardian_repair_records_stop_with_unique_id(env) -> None:  # type: ignore[no-untyped-def]
    from signalpilot.execution.guardian import repair_stop_if_missing

    mgr, ad = env
    _open_position(mgr)
    for _ in range(2):
        assert repair_stop_if_missing(
            mgr.conn, ad, signal_id="s1", symbol="BTC/USDT", side="long", qty=1.0, stop_price=95.0
        )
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
        ad = KuCoinAdapter(
            api_key="k", api_secret="s", passphrase="p", mode="live", market_type="spot"
        )
        ad.connect()
        with pytest.raises(Exception):  # noqa: B017
            ad._request("GET", "/api/v1/market/allTickers", private=False)
        assert route.call_count == 1
        assert ad._rate._paused_until["public"] > time.monotonic() + 5


def test_full_stop_plus_tp_ladder_is_not_a_mismatch(env) -> None:  # type: ignore[no-untyped-def]
    from signalpilot.execution.guardian import reconcile_fill_vs_protection

    mgr, _ = env
    _open_position(mgr, qty=1.0)  # SL 1.0 + TP 1.0
    assert (
        reconcile_fill_vs_protection(mgr.conn, signal_id="s1", position_qty=1.0).qty_mismatch == []
    )
    assert reconcile_fill_vs_protection(
        mgr.conn, signal_id="s1", position_qty=2.0
    ).qty_mismatch == ["s1"]


# -- netted symbol: several signals on one symbol -------------------------------------------


def _second_position(mgr: ExecutionManager) -> None:
    _open_position(mgr, "s2", qty=1.0)


def test_netted_symbol_tp_fill_is_handled_per_signal(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad = env
    _open_position(mgr, "s1", qty=1.0)
    _second_position(mgr)
    mgr.sizer.book.add(OpenPosition("s1", None, 1.0, 1.0, 5.0))
    ad.orders["s1-tp1"] = {"status": "closed", "filled": 0.4}
    ad.position = {"contracts": 1.6}  # venue nets both signals
    rep = FillMonitor(mgr, interval_s=30, max_lookups=10).run_once()
    assert ("tp_fill", "s1") in rep["events"]
    assert storage.get_position(mgr.conn, "s1")["qty"] == pytest.approx(0.6)
    assert storage.get_position(mgr.conn, "s2")["qty"] == 1.0  # untouched


def test_netted_symbol_sl_fill_closes_only_that_signal(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad = env
    _open_position(mgr, "s1")
    _second_position(mgr)
    ad.orders["s1-sl"] = {"status": "closed", "filled": 1.0}
    ad.position = {"contracts": 1.0}  # s2 still live
    FillMonitor(mgr, interval_s=30, max_lookups=10).run_once()
    assert storage.get_position(mgr.conn, "s1")["status"] == "closed"
    assert storage.get_position(mgr.conn, "s2")["status"] == "open"
    legs2 = {o["leg"] for o in storage.list_open_orders(mgr.conn) if o["signal_id"] == "s2"}
    assert {"sl", "tp1"} <= legs2


def test_netted_symbol_cancelled_stop_is_replaced_for_that_signal(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad = env
    _open_position(mgr, "s1")
    _second_position(mgr)
    ad.orders["s1-sl"] = {"status": "cancelled", "filled": 0.0}
    ad.position = {"contracts": 2.0}
    rep = FillMonitor(mgr, interval_s=30, max_lookups=10).run_once()
    assert ("stop_replaced", "s1") in rep["events"]
    stops = [c for c in ad.calls if c[0] == "stop"]
    assert len(stops) == 1 and stops[0][1]["price"] == 95.0 and stops[0][1]["amount"] == 1.0


# -- resize after reduce ---------------------------------------------------------------------


def _lot_info(symbol: str = "BTC/USDT", step: float = 1.0) -> MarketInfo:
    return MarketInfo(
        symbol=symbol,
        base="BTC",
        quote="USDT",
        amount_step=step,
        price_step=0.01,
        min_amount=step,
        amount_increment=str(step),
        price_increment="0.01",
    )


def test_plan_tp_resize_keeps_proportions_and_never_exceeds_position() -> None:
    info = _lot_info(step=1.0)
    plan = plan_tp_resize([(1, 4.0, 105.0), (2, 4.0, 110.0), (3, 4.0, 115.0)], 6.0, info)
    assert [p.leg_index for p in plan] == [1, 2, 3]
    assert [p.qty for p in plan] == [2.0, 2.0, 2.0]
    assert sum(p.qty for p in plan) <= 6.0
    # nothing to do when the ladder already fits
    assert plan_tp_resize([(1, 2.0, 105.0)], 6.0, info) == []


def test_plan_tp_resize_drops_sub_lot_slices_and_keeps_remainder() -> None:
    info = _lot_info(step=1.0)
    plan = plan_tp_resize([(1, 1.0, 105.0), (2, 1.0, 110.0), (3, 1.0, 115.0)], 2.0, info)
    assert sum(p.qty for p in plan) == 2.0 and all(p.qty >= 1.0 for p in plan)


def test_reduce_resizes_tps_and_stop_new_before_old(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad = env
    ad.markets = {"BTC/USDT": _lot_info()}
    storage.upsert_position(
        mgr.conn,
        signal_id="s1",
        symbol="BTC/USDT",
        side="long",
        qty=6.0,
        entry_price=100.0,
        status="open",
        has_stop=True,
    )
    for cid, leg, price in (
        ("s1-sl", "sl", 95.0),
        ("s1-tp1", "tp1", 105.0),
        ("s1-tp2", "tp2", 110.0),
        ("s1-tp3", "tp3", 115.0),
    ):
        storage.upsert_order(
            mgr.conn,
            client_order_id=cid,
            exchange_order_id="e" + cid,
            signal_id="s1",
            leg=leg,
            symbol="BTC/USDT",
            side="sell",
            status="open",
            qty=6.0 if leg == "sl" else 2.0,
            filled=0.0,
            price=price,
        )
    res = mgr.handle_reduce(_sig(), reduce_pct=50.0)
    assert res["ok"] and res["remaining_qty"] == 3.0
    names = ad.names()
    # per group, every new order is placed before any old one is cancelled.
    # Stop replacement also fetches the new SL so a local-only row cannot cancel the old stop.
    assert names == [
        "create_order",
        "tp",
        "tp",
        "tp",
        "cancel_order",
        "cancel_order",
        "cancel_order",
        "stop",
        "fetch_order",
        "cancel_order",
    ]
    open_rows = storage.list_open_orders(mgr.conn)
    tp_total = sum(o["qty"] for o in open_rows if o["leg"].startswith("tp"))
    sl_total = sum(o["qty"] for o in open_rows if o["leg"] == "sl")
    assert tp_total == 3.0 and sl_total == 3.0
    assert {o["leg"] for o in open_rows if o["leg"].startswith("tp")} == {"tp1", "tp2", "tp3"}


def test_failed_tp_resize_keeps_old_ladder_and_rolls_back(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad = env
    ad.markets = {"BTC/USDT": _lot_info()}
    storage.upsert_position(
        mgr.conn,
        signal_id="s1",
        symbol="BTC/USDT",
        side="long",
        qty=4.0,
        entry_price=100.0,
        status="open",
        has_stop=True,
    )
    for cid, leg, price in (("s1-tp1", "tp1", 105.0), ("s1-tp2", "tp2", 110.0)):
        storage.upsert_order(
            mgr.conn,
            client_order_id=cid,
            exchange_order_id="e" + cid,
            signal_id="s1",
            leg=leg,
            symbol="BTC/USDT",
            side="sell",
            status="open",
            qty=2.0,
            filled=0.0,
            price=price,
        )
    ad.fail_tp_after = 1  # first new TP ok, second rejected
    mgr.handle_reduce(_sig(), reduce_pct=50.0)
    rows = [o for o in storage.list_open_orders(mgr.conn) if o["leg"].startswith("tp")]
    assert sorted(o["client_order_id"] for o in rows) == ["s1-tp1", "s1-tp2"]  # old ladder intact
    assert ad.names().count("cancel_order") == 1  # only the rolled-back new TP


def test_reduce_floors_to_whole_lots(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad = env
    ad.markets = {"BTC/USDT": _lot_info()}
    storage.upsert_position(
        mgr.conn,
        signal_id="s1",
        symbol="BTC/USDT",
        side="long",
        qty=3.0,
        entry_price=100.0,
        status="open",
        has_stop=True,
    )
    res = mgr.handle_reduce(_sig(), reduce_pct=50.0)  # 1.5 lots -> 1 lot
    assert res["reduced_qty"] == 1.0 and res["remaining_qty"] == 2.0


# -- lot size / PEPE ---------------------------------------------------------------------------


def test_one_lot_position_gets_single_tp_but_three_lots_get_a_ladder() -> None:
    pepe = MarketInfo(
        symbol="PEPE/USDT",
        base="PEPE",
        quote="USDT",
        amount_step=520000.0,
        price_step=1e-10,
        min_amount=520000.0,
        amount_increment="520000",
        price_increment="0.0000000001",
    )
    kw = dict(
        side="short",
        entry_avg=3.471e-06,
        stop_raw=3.87e-06,
        tp_prices=[3.17e-06, 2.87e-06, 2.57e-06],
        info=pepe,
        tp_split="even",
        tp_custom=None,
    )
    one = plan_protective_orders(position_qty=520000.0, **kw)
    assert len(one.take_profits) == 1 and one.take_profits[0].qty == 520000.0
    three = plan_protective_orders(position_qty=1560000.0, **kw)
    assert [t.qty for t in three.take_profits] == [520000.0] * 3
    assert len({t.price for t in three.take_profits}) == 3


def test_repair_stop_rounds_up_to_lot_step(env) -> None:  # type: ignore[no-untyped-def]
    from signalpilot.execution.guardian import repair_stop_if_missing

    mgr, ad = env
    _open_position(mgr, qty=2.4)
    assert repair_stop_if_missing(
        mgr.conn,
        ad,
        signal_id="s1",
        symbol="BTC/USDT",
        side="long",
        qty=2.4,
        stop_price=95.0,
        info=_lot_info(),
    )
    assert next(c for c in ad.calls if c[0] == "stop")[1]["amount"] == 3.0
    assert storage.get_position(mgr.conn, "s1")["qty"] == pytest.approx(2.4)


# -- entry that ended partially filled ----------------------------------------------------------


def test_final_partial_entry_shrinks_book_to_filled(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad = env
    _queue(mgr, _sig())
    _resting_entry(mgr, qty=4.0)
    mgr.sizer.book.add(OpenPosition("s1", None, 4.0, 4.0, 8.0))
    ad.orders["s1-entry"] = {"status": "closed", "filled": 1.0, "average": 100.0}  # done, 1 of 4
    FillMonitor(mgr, interval_s=30).run_once()
    assert mgr.sizer.book.get("s1").open_risk_usdt == pytest.approx(2.0)


# -- empty lookups (stop-order lookup robustness) -------------------------------------------------


def test_empty_stop_lookup_backs_off_then_cross_checks_open_lists(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad = env
    _open_position(mgr)
    ad.position = {"contracts": 1.0}
    ad.open_orders = [{"clientOrderId": "s1-sl"}, {"clientOrderId": "s1-tp1"}]
    now = [1000.0]
    mon = FillMonitor(mgr, interval_s=30, max_lookups=10, clock=lambda: now[0])
    for _ in range(12):  # orders unknown to the fake: every lookup is empty
        mon.run_once()
        now[0] += 31
    looks = [c for c in ad.calls if c[0] == "fetch_order"]
    assert len(looks) < 2 * 12  # exponential backoff, not one lookup per order per tick
    assert ad.names().count("fetch_open_orders") == 2  # one per protective order, 10 min cooldown
    # still listed on the venue -> no state change
    assert "stop" not in ad.names()


def test_stop_missing_from_venue_lists_is_replaced_after_cross_check(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad = env
    _open_position(mgr)
    ad.position = {"contracts": 1.0}
    ad.open_orders = []  # neither active nor stop list has it
    now = [1000.0]
    mon = FillMonitor(mgr, interval_s=30, max_lookups=10, clock=lambda: now[0])
    for _ in range(12):
        mon.run_once()
        now[0] += 31
    assert any(c[0] == "stop" for c in ad.calls)
    row = mgr.conn.execute(
        "select count(*) from risk_audit where action='protective_order_not_found'"
    ).fetchone()
    assert row[0] >= 1


def test_lagging_position_read_does_not_hide_a_tp_fill(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad = env
    _open_position(mgr, qty=1.0)
    ad.orders["s1-tp1"] = {"status": "closed", "filled": 0.5}
    ad.position = {"contracts": 1.0}  # stale read, still the old size
    rep = FillMonitor(mgr, interval_s=30, max_lookups=10).run_once()
    assert ("tp_fill", "s1") in rep["events"]
    assert storage.get_position(mgr.conn, "s1")["qty"] == pytest.approx(0.5)
