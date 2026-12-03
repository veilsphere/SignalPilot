"""MTB BE fields: material hash, tighten-only move_stop, be_stop close path."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest

from signalpilot.config import load_config
from signalpilot.execution.close_mirror import SiteCloseMirror, get_row
from signalpilot.execution.manager import ExecutionManager, _stop_move_allowed
from signalpilot.execution.tp_plan import resolve_tp_plan
from signalpilot.notify import templates as tpl
from signalpilot.risk.limits import OpenPosition
from signalpilot.risk.settings import load_risk_settings
from signalpilot.risk.sizing import size_position
from signalpilot.signals.client import MtbClientError
from signalpilot.signals.models import (
    NormalizedSignal,
    TakeProfitLevel,
    material_hash,
    normalize_signal,
)
from signalpilot.signals.poller import SignalPoller
from signalpilot.storage import db as storage

FIXTURES = Path(__file__).resolve().parent / "fixtures"
SYNTHETIC_BE_STOP = FIXTURES / "mtb_synthetic_be_stop.json"


def _base_raw(**extra: Any) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "id": "be1",
        "symbol": "BTC/USDT",
        "side": "short",
        "entry": 100.0,
        "sl": 110.0,
        "initial_sl": 110.0,
        "sl_updated_at": None,
        "stop_moved_to_be": False,
        "tps": [{"id": "tp1", "price": 90.0, "portion": 1.0, "active": True}],
        "status": "open",
        "updated_at": "2026-12-03T10:00:00+00:00",
    }
    raw.update(extra)
    return raw


def test_material_hash_tracks_sl_be_fields_not_updated_at() -> None:
    a = _base_raw()
    b = _base_raw(updated_at="2026-12-03T10:05:00+00:00")
    assert material_hash(a) == material_hash(b)
    # Flag-only flip is NOT material (MTB can set stop_moved_to_be before sl moves).
    flag_only = _base_raw(stop_moved_to_be=True)
    assert material_hash(flag_only) == material_hash(a)
    c = _base_raw(sl=100.0, stop_moved_to_be=True, sl_updated_at="2026-12-03T10:01:00+00:00")
    assert material_hash(c) != material_hash(a)
    d = _base_raw(initial_sl=109.0)
    assert material_hash(d) != material_hash(a)


def test_normalize_parses_stop_moved_to_be() -> None:
    sig = normalize_signal(_base_raw(stop_moved_to_be=True, sl=100.0))
    assert sig is not None
    assert sig.stop_moved_to_be is True
    assert sig.sl == 100.0
    assert sig.initial_sl == 110.0


def test_stop_move_allowed_rejects_loosen_keeps_envelope() -> None:
    # short: lower SL is tighter; higher is looser / widens past initial.
    assert (
        _stop_move_allowed(side="short", new_sl=105.0, current_sl=110.0, initial_sl=110.0)
        is None
    )
    assert (
        _stop_move_allowed(side="short", new_sl=112.0, current_sl=110.0, initial_sl=110.0)
        == "sl_widens_initial"
    )
    assert (
        _stop_move_allowed(side="short", new_sl=108.0, current_sl=105.0, initial_sl=110.0)
        == "sl_loosens"
    )
    assert (
        _stop_move_allowed(side="long", new_sl=97.0, current_sl=95.0, initial_sl=95.0) is None
    )
    assert (
        _stop_move_allowed(side="long", new_sl=96.0, current_sl=97.0, initial_sl=95.0)
        == "sl_loosens"
    )


class FakeAdapter:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.orders: dict[str, dict[str, Any]] = {}
        self.fail_place = False
        self.fail_fetch_new = False
        self.fail_cancel_verify = False
        self.position: dict[str, Any] | None = {"contracts": 1.0, "side": "short"}

    def supports_client_order_id(self) -> bool:
        return True

    def load_markets(self) -> dict:
        return {}

    def fetch_order(self, oid, symbol=None, *, client_order_id=None):  # type: ignore[no-untyped-def]
        self.calls.append(("fetch_order", {"cid": client_order_id, "oid": oid}))
        cid = client_order_id or ""
        if self.fail_fetch_new and cid and cid != "mtbbe1sl0":
            return None
        row = self.orders.get(cid)
        if row is None:
            return None
        return dict(row)

    def fetch_position(self, symbol):  # type: ignore[no-untyped-def]
        return self.position

    def fetch_open_orders(self, symbol=None):  # type: ignore[no-untyped-def]
        return [dict(v) for v in self.orders.values() if v.get("status") == "open"]

    def place_protective_stop(self, symbol, side, amount, stop_price, **kw):  # type: ignore[no-untyped-def]
        cid = kw.get("client_order_id")
        self.calls.append(
            ("place_stop", {"cid": cid, "price": stop_price, "amount": amount, "side": side})
        )
        if self.fail_place:
            raise RuntimeError("place failed")
        row = {
            "id": f"ex-{cid}",
            "clientOrderId": cid,
            "status": "open",
            "price": stop_price,
            "amount": amount,
            "reduceOnly": True,
        }
        self.orders[str(cid)] = row
        return row

    def cancel_order(self, oid, symbol=None, **kw):  # type: ignore[no-untyped-def]
        cid = kw.get("client_order_id")
        self.calls.append(("cancel_order", {"cid": cid, "oid": oid}))
        if cid in self.orders:
            if self.fail_cancel_verify:
                return {}
            self.orders[cid] = {**self.orders[cid], "status": "cancelled"}
        return {}

    def create_order(self, symbol, side, order_type, amount, price=None, **kw):  # type: ignore[no-untyped-def]
        self.calls.append(
            ("create_order", {"side": side, "type": order_type, "amount": amount, **kw})
        )
        return {"id": "close-1", "status": "closed", "filled": amount}

    def names(self) -> list[str]:
        return [c[0] for c in self.calls]


def _cfg(tmp_path: Path, **extra: Any):
    overrides: dict[str, Any] = {
        "mode": "paper",
        "data_dir": str(tmp_path / "data"),
        "exchange": {"market_type": "usdt_swap"},
        "exits": {"honor_site_close": True},
        "recovery": {"block_entries_until_reconciled": False},
        "notifications": {"trade_alerts": True},
    }
    overrides.update(extra)
    return load_config(overrides=overrides)


def _seed_short(mgr: ExecutionManager, sid: str = "be1", *, sl: float = 110.0) -> None:
    storage.upsert_position(
        mgr.conn,
        signal_id=sid,
        symbol="BTC/USDT",
        side="short",
        qty=1.0,
        entry_price=100.0,
        status="open",
        has_stop=True,
    )
    storage.upsert_order(
        mgr.conn,
        client_order_id="mtbbe1sl0",
        exchange_order_id="ex-old",
        signal_id=sid,
        leg="sl",
        symbol="BTC/USDT",
        side="buy",
        status="open",
        qty=1.0,
        filled=0.0,
        price=sl,
    )
    mgr.adapter.orders["mtbbe1sl0"] = {  # type: ignore[attr-defined]
        "id": "ex-old",
        "clientOrderId": "mtbbe1sl0",
        "status": "open",
        "price": sl,
        "amount": 1.0,
    }


def test_move_stop_places_new_before_cancel_and_alerts_be(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    ad = FakeAdapter()
    mgr = ExecutionManager(_cfg(tmp_path), ad, storage.connect(tmp_path / "t.db"))
    storage.init_schema(mgr.conn)
    mgr.start()
    mgr.mark_reconciled()
    _seed_short(mgr)
    sent: list[str] = []

    class _Alerts:
        def alert(self, kind, signal_id, text, *, extra=""):  # type: ignore[no-untyped-def]
            sent.append(f"{kind}|{extra}|{text}")

        def entry_filled(self, **k):  # type: ignore[no-untyped-def]
            pass

        def tp_hit(self, **k):  # type: ignore[no-untyped-def]
            pass

        def sl_hit(self, **k):  # type: ignore[no-untyped-def]
            pass

        def position_closed(self, **k):  # type: ignore[no-untyped-def]
            pass

    mgr.trade_alerts = _Alerts()  # type: ignore[assignment]
    sig = NormalizedSignal(
        id="be1",
        symbol="BTC/USDT",
        side="short",
        entry=100.0,
        sl=100.0,
        initial_sl=110.0,
        stop_moved_to_be=True,
        sl_updated_at=datetime.now(UTC),
        status="open",
        tps=[TakeProfitLevel(price=90.0, portion=1.0)],
        raw=_base_raw(sl=100.0, stop_moved_to_be=True),
    )
    out = mgr.handle_move_stop(sig)
    assert out.get("ok") is True, out
    names = ad.names()
    assert names.index("place_stop") < names.index("cancel_order")
    assert names.count("place_stop") == 1
    live = [o for o in ad.orders.values() if o.get("status") == "open"]
    assert len(live) == 1
    assert float(live[0]["price"]) == pytest.approx(100.0)
    assert any("BE" in s or "be" in s.lower() or "break" in s.lower() for s in sent)
    # Loosen ignored.
    loos = mgr.handle_move_stop(sig.model_copy(update={"sl": 105.0, "stop_moved_to_be": False}))
    assert loos.get("reason") == "sl_loosens"
    assert names.count("place_stop") == ad.names().count("place_stop") == 1
    assert len(sent) == 1


def test_move_stop_alerts_once_when_old_cancel_fails_then_reconciler_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    ad = FakeAdapter()
    ad.fail_cancel_verify = True
    mgr = ExecutionManager(_cfg(tmp_path), ad, storage.connect(tmp_path / "t.db"))
    storage.init_schema(mgr.conn)
    mgr.start()
    mgr.mark_reconciled()
    _seed_short(mgr)
    sent: list[str] = []
    texts: list[str] = []

    class _Alerts:
        def alert(self, kind, signal_id, text, *, extra=""):  # type: ignore[no-untyped-def]
            sent.append(f"{kind}|{extra}")
            texts.append(str(text))

        def sl_moved(self, **k):  # type: ignore[no-untyped-def]
            sent.append(f"sl_moved|{k.get('new_sl')}")

        def entry_filled(self, **k):  # type: ignore[no-untyped-def]
            pass

        def tp_hit(self, **k):  # type: ignore[no-untyped-def]
            pass

        def sl_hit(self, **k):  # type: ignore[no-untyped-def]
            pass

        def position_closed(self, **k):  # type: ignore[no-untyped-def]
            pass

    mgr.trade_alerts = _Alerts()  # type: ignore[assignment]
    sig = NormalizedSignal(
        id="be1",
        symbol="BTC/USDT",
        side="short",
        entry=100.0,
        sl=100.0,
        initial_sl=110.0,
        stop_moved_to_be=True,
        status="open",
        raw=_base_raw(sl=100.0, stop_moved_to_be=True),
    )
    out = mgr.handle_move_stop(sig)
    assert out.get("ok") is True
    assert out.get("old_cancel_ok") is False
    assert sum(1 for s in sent if s.startswith("move_stop_old_cancel_pending")) == 1
    assert texts and "Previous stop cancel pending" in texts[0]
    assert "BTC/USDT" in texts[0]
    assert "#be1" in texts[0]
    # Both stops still open on the fake venue (cancel verify failed).
    open_sl = [
        o
        for o in storage.list_open_orders(mgr.conn)
        if o.get("signal_id") == "be1" and str(o.get("leg")).lower() == "sl"
        and str(o.get("status")).lower() in ("open", "partial", "submitted")
    ]
    assert len(open_sl) == 2
    # Reconciler retry path: flip cancel verify so the surplus cancel succeeds.
    ad.fail_cancel_verify = False
    n = mgr.retry_surplus_stop_cancels()
    assert n >= 1
    live = [
        o
        for o in storage.list_open_orders(mgr.conn)
        if o.get("signal_id") == "be1" and str(o.get("leg")).lower() == "sl"
        and str(o.get("status")).lower() in ("open", "partial", "submitted")
    ]
    assert len(live) == 1
    assert float(live[0]["price"]) == pytest.approx(100.0)


def test_move_stop_keeps_old_when_new_verify_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    ad = FakeAdapter()
    ad.fail_fetch_new = True
    mgr = ExecutionManager(_cfg(tmp_path), ad, storage.connect(tmp_path / "t.db"))
    storage.init_schema(mgr.conn)
    mgr.start()
    mgr.mark_reconciled()
    _seed_short(mgr)
    sig = NormalizedSignal(
        id="be1",
        symbol="BTC/USDT",
        side="short",
        entry=100.0,
        sl=100.0,
        initial_sl=110.0,
        stop_moved_to_be=True,
        status="open",
        raw=_base_raw(sl=100.0),
    )
    out = mgr.handle_move_stop(sig)
    assert out.get("ok") is False
    assert out.get("reason") == "sl_verify_failed"
    assert ad.orders["mtbbe1sl0"]["status"] == "open"
    assert "cancel_order" not in ad.names()


class FakeMtb:
    def __init__(self) -> None:
        self.status: dict[str, Any] = {}
        self.error: Exception | None = None
        self.calls = 0

    def get_signal(self, sid: str) -> NormalizedSignal:
        self.calls += 1
        if self.error is not None:
            raise self.error
        st = self.status.get(sid, "open")
        if isinstance(st, NormalizedSignal):
            return st
        return NormalizedSignal(
            id=sid,
            status=st,
            close_reason="be_stop" if st == "closed" else None,
            raw={"id": sid, "status": st},
        )


class Clock:
    def __init__(self) -> None:
        self.t = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += timedelta(seconds=seconds)


def test_be_stop_close_uses_stop_exit_alert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    ad = FakeAdapter()
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    mgr = ExecutionManager(_cfg(tmp_path), ad, conn)
    mgr.start()
    _seed_short(mgr)
    clock = Clock()
    mtb = FakeMtb()
    sent: list[str] = []
    mirror = SiteCloseMirror(mgr, client=mtb, notify=sent.append, clock=clock)
    closed = NormalizedSignal(
        id="be1",
        status="closed",
        close_reason="be_stop",
        side="short",
        symbol="BTC/USDT",
        raw={"id": "be1", "status": "closed", "close_reason": "be_stop"},
    )
    assert mirror.observe(closed)["action"] == "watching"
    clock.advance(15)
    mtb.status["be1"] = closed
    out = mirror.tick()
    assert out["closes"][0]["action"] == "closed"
    assert len([c for c in ad.calls if c[0] == "create_order"]) == 1
    close = [c[1] for c in ad.calls if c[0] == "create_order"][0]
    assert close.get("reduce_only") is True
    assert close["amount"] == 1.0
    assert sent
    body = sent[0]
    assert "be_stop" in body.lower() or "break" in body.lower() or "BE" in body


def test_get_by_id_statuses_never_infer_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """200 closed confirms; 200 open reopens; 403/404/delayed/timeout keep watching."""
    monkeypatch.chdir(tmp_path)
    ad = FakeAdapter()
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    mgr = ExecutionManager(_cfg(tmp_path), ad, conn)
    mgr.start()
    _seed_short(mgr)
    clock = Clock()
    mtb = FakeMtb()
    mirror = SiteCloseMirror(mgr, client=mtb, clock=clock)
    mirror.observe(
        NormalizedSignal(
            id="be1", status="closed", close_reason="tp1", raw={"id": "be1", "status": "closed"}
        )
    )
    # timeout
    mtb.error = MtbClientError("MyTraderBot request timeout: ReadTimeout")
    clock.advance(20)
    mirror.tick()
    assert get_row(conn, "be1")["state"] == "watching"
    assert "create_order" not in ad.names()
    # 404 delayed
    mtb.error = MtbClientError("delayed", status_code=404)
    clock.advance(40)
    mirror.tick()
    assert get_row(conn, "be1")["state"] == "watching"
    # 200 open → reopen
    mtb.error = None
    mtb.status["be1"] = "open"
    clock.advance(40)
    mirror.tick()
    assert get_row(conn, "be1")["state"] == "reopened"
    # re-arm close + 200 closed confirms
    mirror.observe(
        NormalizedSignal(
            id="be1", status="closed", close_reason="be_stop", raw={"id": "be1", "status": "closed"}
        )
    )
    clock.advance(20)
    mtb.status["be1"] = NormalizedSignal(
        id="be1",
        status="closed",
        close_reason="be_stop",
        raw={"id": "be1", "status": "closed", "close_reason": "be_stop"},
    )
    out = mirror.tick()
    assert out["closes"][0]["action"] == "closed"


def test_lookup_error_kind_prefers_structured_body() -> None:
    from signalpilot.execution import mtb_lookup as ml

    assert (
        ml.lookup_error_kind(
            MtbClientError("x", status_code=404, body={"detail": "delayed"})
        )
        == "delayed"
    )
    assert (
        ml.lookup_error_kind(
            MtbClientError("x", status_code=404, body={"detail": "not_found"})
        )
        == "not_found"
    )
    assert (
        ml.lookup_error_kind(
            MtbClientError(
                "x",
                status_code=403,
                body={"detail": {"error": "live_locked", "live_locked": True}},
            )
        )
        == "forbidden"
    )
    assert ml.lookup_error_kind(MtbClientError("delayed", status_code=404)) == "delayed"
    assert ml.lookup_error_kind(MtbClientError("not_found", status_code=404)) == "not_found"


def test_get_by_id_403_404_never_close_and_persistent_alert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    ad = FakeAdapter()
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    mgr = ExecutionManager(
        _cfg(tmp_path, reconciler={"persistent_404_alert_checks": 3}),
        ad,
        conn,
    )
    mgr.start()
    _seed_short(mgr)
    clock = Clock()
    mtb = FakeMtb()
    sent: list[str] = []
    mirror = SiteCloseMirror(mgr, client=mtb, notify=sent.append, clock=clock)
    mirror.observe(
        NormalizedSignal(
            id="be1", status="closed", close_reason="tp1", raw={"id": "be1", "status": "closed"}
        )
    )
    for exc in (
        MtbClientError(
            "live_locked",
            status_code=403,
            body={"detail": {"error": "no live access", "live_locked": True}},
        ),
        MtbClientError("not_found", status_code=404, body={"detail": "not_found"}),
        MtbClientError("delayed", status_code=404, body={"detail": "delayed"}),
    ):
        mtb.error = exc
        clock.advance(20)
        mirror.tick()
        assert "create_order" not in ad.names()
        row = get_row(conn, "be1")
        assert row is not None and row["state"] == "watching"

    from signalpilot.execution import mtb_lookup as ml

    ml.ensure_schema(conn)
    # Delayed 404 never closes and never alerts even after many failures over 15+ min.
    ml.record_lookup_success(conn, "be1")
    delayed_sent_before = len(sent)
    for _ in range(6):
        clock.advance(5 * 60)
        ml.record_lookup_failure(
            conn,
            "be1",
            status_code=404,
            now=clock(),
            held=True,
            alert_checks=3,
            min_span_seconds=15 * 60,
            notify=sent.append,
            lang="en",
            symbol="BTC/USDT",
            side="short",
            error="delayed",
            kind="delayed",
        )
    assert len(sent) == delayed_sent_before
    st = ml.get_state(conn, "be1")
    assert int((st or {}).get("consecutive_failures") or 0) == 0
    assert int((st or {}).get("alerted") or 0) == 0

    # 403 never fires the persistent-404 alert.
    ml.record_lookup_success(conn, "be1")
    for _ in range(3):
        clock.advance(5 * 60)
        ml.record_lookup_failure(
            conn,
            "be1",
            status_code=403,
            now=clock(),
            held=True,
            alert_checks=3,
            min_span_seconds=15 * 60,
            notify=sent.append,
            lang="en",
            symbol="BTC/USDT",
            side="short",
            kind="forbidden",
        )
    assert len(sent) == delayed_sent_before

    # not_found still alerts once after 3 checks / 15 min for a HELD signal.
    ml.record_lookup_success(conn, "be1")
    for _ in range(3):
        # 3 × 8m ⇒ span 16m from first→third (≥15m threshold).
        clock.advance(8 * 60)
        ml.record_lookup_failure(
            conn,
            "be1",
            status_code=404,
            now=clock(),
            held=True,
            alert_checks=3,
            min_span_seconds=15 * 60,
            notify=sent.append,
            lang="en",
            symbol="BTC/USDT",
            side="short",
            error="not_found",
            kind="not_found",
        )
    unreachable = [
        s
        for s in sent
        if "unreachable" in s.lower() or "404" in s or "signal" in s.lower()
    ]
    assert len(unreachable) == 1
    # Clear on success; need another full streak for a second alert.
    ml.record_lookup_success(conn, "be1")
    before = len(sent)
    for _ in range(3):
        clock.advance(8 * 60)
        ml.record_lookup_failure(
            conn,
            "be1",
            status_code=404,
            now=clock(),
            held=True,
            alert_checks=3,
            min_span_seconds=15 * 60,
            notify=sent.append,
            lang="en",
            symbol="BTC/USDT",
            side="short",
            kind="not_found",
        )
    assert len(sent) == before + 1


def test_render_sl_moved_be_and_generic() -> None:
    be = tpl.render_sl_moved(
        signal_id="be1",
        symbol="BTC/USDT",
        side="short",
        old_sl=110.0,
        new_sl=100.0,
        to_breakeven=True,
        lang="en",
    )
    assert "BE" in be or "break" in be.lower()
    assert "110" in be and "100" in be
    gen = tpl.render_sl_moved(
        signal_id="be1",
        symbol="BTC/USDT",
        side="short",
        old_sl=110.0,
        new_sl=105.0,
        to_breakeven=False,
        lang="en",
    )
    assert "SL moved" in gen
    fa = tpl.render_sl_moved(
        signal_id="be1",
        symbol="BTC/USDT",
        side="short",
        old_sl=110.0,
        new_sl=100.0,
        to_breakeven=True,
        lang="fa",
    )
    assert fa and "110" in fa


def test_render_move_stop_old_cancel_pending_i18n() -> None:
    en = tpl.render_move_stop_old_cancel_pending(
        signal_id="be1",
        symbol="BTC/USDT",
        lang="en",
    )
    assert "Previous stop cancel pending" in en
    assert "BTC/USDT" in en
    assert "#be1" in en
    fa = tpl.render_move_stop_old_cancel_pending(
        signal_id="be1",
        symbol="BTC/USDT",
        lang="fa",
    )
    assert "لغو حد ضرر قبلی" in fa
    assert "BTC/USDT" in fa
    assert "#be1" in fa


def test_flag_only_be_window_then_real_sl_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """stop_moved_to_be can flip before sl moves — no SignalUpdated / no BE action."""
    monkeypatch.chdir(tmp_path)
    ad = FakeAdapter()
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    mgr = ExecutionManager(_cfg(tmp_path), ad, conn)
    mgr.start()
    mgr.mark_reconciled()
    _seed_short(mgr, sl=110.0)
    mgr.sizer.book.add(
        OpenPosition(
            signal_id="be1",
            strategy_id=None,
            initial_qty=1.0,
            remaining_qty=1.0,
            initial_risk_usdt=10.0,
        )
    )
    sent: list[str] = []

    class _Alerts:
        def alert(self, kind, signal_id, text, *, extra=""):  # type: ignore[no-untyped-def]
            sent.append(f"{kind}|{extra}|{text}")

        def sl_moved(self, **k):  # type: ignore[no-untyped-def]
            sent.append(f"sl_moved|{k.get('new_sl')}|be={k.get('to_breakeven')}")

        def entry_filled(self, **k):  # type: ignore[no-untyped-def]
            pass

        def tp_hit(self, **k):  # type: ignore[no-untyped-def]
            pass

        def sl_hit(self, **k):  # type: ignore[no-untyped-def]
            pass

        def position_closed(self, **k):  # type: ignore[no-untyped-def]
            pass

    mgr.trade_alerts = _Alerts()  # type: ignore[assignment]
    events: list[Any] = []
    poller = SignalPoller(None, conn, mgr.config, on_event=events.append)  # type: ignore[arg-type]
    poller.refresh_truncated = False

    initial = normalize_signal(_base_raw())
    assert initial is not None
    storage.upsert_processed(
        conn,
        signal_id="be1",
        status="open",
        raw_hash=initial.raw_hash(),
        symbol="BTC/USDT",
        side="short",
        clear_skip=True,
    )

    # (1) Flag true, sl still initial, sl_updated_at null.
    flag_raw = _base_raw(stop_moved_to_be=True, updated_at="2026-12-03T10:01:00+00:00")
    assert material_hash(flag_raw) == material_hash(_base_raw())
    flag_sig = normalize_signal(flag_raw)
    assert flag_sig is not None
    assert flag_sig.stop_moved_to_be is True
    assert flag_sig.sl == 110.0
    assert flag_sig.sl_updated_at is None
    assert poller.process_signal(flag_sig) == []
    assert not any(e.kind == "SignalUpdated" for e in events)
    noop = mgr.handle_move_stop(flag_sig)
    assert noop.get("reason") == "sl_unchanged"
    assert "place_stop" not in ad.names()
    assert sent == []
    book_pos = mgr.sizer.book.get("be1")
    assert book_pos is not None and book_pos.breakeven is False

    # (2) Real BE: sl → entry, sl_updated_at set, flag true → one tighten + one BE alert.
    be_raw = _base_raw(
        sl=100.0,
        stop_moved_to_be=True,
        sl_updated_at="2026-12-03T10:02:00+00:00",
        updated_at="2026-12-03T10:02:00+00:00",
    )
    assert material_hash(be_raw) != material_hash(flag_raw)
    be_sig = normalize_signal(be_raw)
    assert be_sig is not None
    batch = poller.process_signal(be_sig)
    assert len(batch) == 1 and batch[0].kind == "SignalUpdated"
    out = mgr.handle_move_stop(be_sig)
    assert out.get("ok") is True and out.get("breakeven") is True
    assert ad.names().count("place_stop") == 1
    assert ad.names().index("place_stop") < ad.names().index("cancel_order")
    assert len([s for s in sent if s.startswith("sl_moved") or "BE" in s]) == 1
    assert mgr.sizer.book.get("be1") is not None
    assert mgr.sizer.book.get("be1").breakeven is True  # type: ignore[union-attr]


def _synthetic_be_stop_signal() -> dict[str, Any]:
    envelope = cast(dict[str, Any], json.loads(SYNTHETIC_BE_STOP.read_text(encoding="utf-8")))
    signal = envelope.get("signal")
    assert isinstance(signal, dict)
    return signal


def test_synthetic_be_stop_normalize_and_sizing_and_tp_plan() -> None:
    raw = _synthetic_be_stop_signal()
    sig = normalize_signal(raw)
    assert sig is not None
    assert sig.close_reason == "be_stop"
    assert sig.stop_moved_to_be is True
    assert sig.sl == pytest.approx(99.8)
    assert sig.initial_sl == pytest.approx(105.0)
    assert sig.entry == pytest.approx(100.0)
    assert sig.sl_updated_at is not None
    assert sig.tp_management_mode == "channel_ladder"
    assert [tp.active for tp in sig.tps] == [True, True, True]
    assert [tp.portion for tp in sig.tps] == pytest.approx([0.33, 0.33, 0.34])
    assert sig.tps[0].hit_at is not None
    assert sig.tps[1].hit_at is None

    # Sizing uses initial_sl: risk distance |100-105|=5.0, not |100-99.8|.
    assert abs(float(sig.entry) - float(sig.initial_sl)) == pytest.approx(5.0)
    from signalpilot.config import SizingConfig

    sized = size_position(
        sig,
        equity=10_000.0,
        config=SizingConfig(),
        settings=load_risk_settings(max_risk_pct=5.0),
    )
    assert sized.ok
    assert sized.stop == pytest.approx(105.0)
    assert sized.stop_distance_pct == pytest.approx(5.0)

    plan = resolve_tp_plan(sig, tp_split="even")
    assert plan.single_full_tp is False
    assert len(plan.legs) == 3
    assert plan.portions == pytest.approx([0.33, 0.33, 0.34])

    # Legacy / mode-absent rule unchanged: TP1 @ 100% (do not force ladder).
    legacy = resolve_tp_plan(
        sig.model_copy(update={"tp_management_mode": "legacy_single_tp"}),
        tp_split="even",
    )
    assert legacy.single_full_tp is True
    assert legacy.portions == [1.0]
    absent_tps = [
        TakeProfitLevel(price=tp.price, portion=tp.portion, id=tp.id, active=None)
        for tp in sig.tps
    ]
    absent = resolve_tp_plan(
        sig.model_copy(update={"tp_management_mode": None, "tps": absent_tps}),
        tp_split="even",
    )
    assert absent.single_full_tp is True
    assert absent.portions == [1.0]


def test_synthetic_be_stop_close_mirrored_as_stop_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    ad = FakeAdapter()
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    mgr = ExecutionManager(_cfg(tmp_path), ad, conn)
    mgr.start()
    raw = _synthetic_be_stop_signal()
    closed = normalize_signal(raw)
    assert closed is not None and closed.id == "syn-be-stop-01"
    assert closed.close_reason == "be_stop"
    _seed_short(mgr, sid="syn-be-stop-01", sl=99.8)
    clock = Clock()
    mtb = FakeMtb()
    sent: list[str] = []
    mirror = SiteCloseMirror(mgr, client=mtb, notify=sent.append, clock=clock)
    assert mirror.observe(closed)["action"] == "watching"
    clock.advance(15)
    mtb.status["syn-be-stop-01"] = closed
    out = mirror.tick()
    closes = out.get("closes") or []
    assert closes and closes[0]["action"] == "closed"
    assert len([c for c in ad.calls if c[0] == "create_order"]) == 1
    assert sent
    body = sent[0].lower()
    assert "be_stop" in body or "break" in body or "be" in body
