"""MTB BE fields: material hash, tighten-only move_stop, be_stop close path."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from signalpilot.config import load_config
from signalpilot.execution.close_mirror import SiteCloseMirror, get_row
from signalpilot.execution.manager import ExecutionManager, _stop_move_allowed
from signalpilot.notify import templates as tpl
from signalpilot.signals.client import MtbClientError
from signalpilot.signals.models import (
    NormalizedSignal,
    TakeProfitLevel,
    material_hash,
    normalize_signal,
)
from signalpilot.storage import db as storage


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
    for status, msg in (
        (403, "no live access"),
        (404, "not_found"),
        (404, "delayed"),
    ):
        mtb.error = MtbClientError(msg, status_code=status)
        clock.advance(20)
        mirror.tick()
        assert "create_order" not in ad.names()
        row = get_row(conn, "be1")
        assert row is not None and row["state"] == "watching"

    # Persistent 404 on held signal via reconciler helper path.
    from signalpilot.execution import mtb_lookup as ml

    ml.ensure_schema(conn)
    for _ in range(3):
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
        )
    unreachable = [
        s
        for s in sent
        if "unreachable" in s.lower() or "404" in s or "signal" in s.lower()
    ]
    assert len(unreachable) >= 1
    # Clear on success.
    ml.record_lookup_success(conn, "be1")
    before = len(sent)
    for _ in range(3):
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
        )
    # Counter restarted — need another full streak; one more alert only after streak.
    assert len(sent) == before or len(sent) == before + 1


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
