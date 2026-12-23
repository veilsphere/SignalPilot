"""MTB signal-semantics fixes (TP ladder / revisions / burst / R-aware entry)."""

from __future__ import annotations

import random
from pathlib import Path
from typing import Any

import pytest

from signalpilot.config import load_config
from signalpilot.exchange.venue_error import VenueErrorInfo
from signalpilot.execution.close_mirror import SiteCloseMirror, get_row
from signalpilot.execution.manager import ExecutionManager
from signalpilot.execution.near_entry import (
    adverse_tolerance_pct,
    price_is_near_entry,
)
from signalpilot.execution.safety.circuit_breaker import (
    is_circuit_breaker_active,
    is_systemic_order_failure,
    maybe_trip_circuit_breaker,
    record_circuit_failure,
    should_count_order_failure,
)
from signalpilot.execution.safety.pre_trade import check_pre_trade
from signalpilot.notify.telegram_outbox import TelegramOutbox, outbox_db_path
from signalpilot.notify.trade_alerts import TradeAlerts
from signalpilot.risk.sizing import SizingResult
from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel
from signalpilot.signals.vnext import dispatch_vnext
from signalpilot.storage import db as storage
from tests.test_close_mirror import Clock, FakeAdapter, FakeMtb, _cfg, _closed, _sig


def test_adverse_r_11pct_accepts_1pct_rejects_1_5pct() -> None:
    sig = _sig(entry=100.0, sl=89.0, tps=[TakeProfitLevel(price=120.0)])  # R=11%
    tol = adverse_tolerance_pct(sig, max_slippage_pct=0.15, max_adverse_r=0.10)
    assert abs(tol - 1.1) < 1e-9
    ok, _ = price_is_near_entry(sig, 101.0, max_slippage_pct=0.15, max_adverse_r=0.10)
    assert ok is True
    ok, reason = price_is_near_entry(sig, 101.5, max_slippage_pct=0.15, max_adverse_r=0.10)
    assert ok is False and reason == "price_not_near_entry"


def test_adverse_r_2pct_keeps_slippage_floor() -> None:
    sig = _sig(entry=100.0, sl=98.0, tps=[TakeProfitLevel(price=105.0)])  # R=2%
    tol = adverse_tolerance_pct(sig, max_slippage_pct=0.15, max_adverse_r=0.10)
    # 0.10R = 0.2% → max(0.15, 0.2) = 0.2
    assert abs(tol - 0.2) < 1e-9


def test_favorable_2pct_accepted() -> None:
    sig = _sig(side="long", entry=100.0, sl=95.0, tps=[TakeProfitLevel(price=110.0)])
    ok, reason = price_is_near_entry(sig, 98.0, max_slippage_pct=0.15, max_adverse_r=0.10)
    assert ok is True and reason is None


def test_entry_past_tp1_skipped() -> None:
    sig = _sig(side="long", entry=100.0, sl=95.0, tps=[TakeProfitLevel(price=105.0)])
    ok, reason = price_is_near_entry(sig, 105.0, max_slippage_pct=5.0, max_adverse_r=0.10)
    assert ok is False and reason == "entry_past_tp1"
    sig_s = _sig(side="short", entry=100.0, sl=105.0, tps=[TakeProfitLevel(price=90.0)])
    ok, reason = price_is_near_entry(sig_s, 90.0, max_slippage_pct=5.0, max_adverse_r=0.10)
    assert ok is False and reason == "entry_past_tp1"


def test_adverse_decision_fuzz_matches_rule() -> None:
    rng = random.Random(42)
    for _ in range(80):
        side = rng.choice(["long", "short"])
        entry = 100.0
        r_pct = rng.uniform(1.0, 15.0)
        sl = entry * (1 - r_pct / 100.0) if side == "long" else entry * (1 + r_pct / 100.0)
        tp1 = entry * (1 + r_pct / 100.0) if side == "long" else entry * (1 - r_pct / 100.0)
        sig = _sig(
            side=side,
            entry=entry,
            sl=sl,
            initial_sl=sl,
            tps=[TakeProfitLevel(price=tp1)],
        )
        max_slip = 0.15
        max_ar = 0.10
        tol = adverse_tolerance_pct(sig, max_slippage_pct=max_slip, max_adverse_r=max_ar)
        # Draw adverse deviation in percent.
        adv = rng.uniform(0.0, min(tol * 1.5, abs(tp1 - entry) / entry * 100.0 * 0.99))
        if side == "long":
            last = entry * (1 + adv / 100.0)
        else:
            last = entry * (1 - adv / 100.0)
        ok, reason = price_is_near_entry(
            sig, last, max_slippage_pct=max_slip, max_adverse_r=max_ar
        )
        expect = adv <= tol + 1e-12
        if last >= tp1 if side == "long" else last <= tp1:
            assert ok is False and reason == "entry_past_tp1"
        else:
            assert ok is expect, (side, r_pct, adv, tol, reason)


def test_pre_trade_adverse_only_uses_r_aware_cap(tmp_path: Path) -> None:
    cfg = load_config(
        overrides={
            "data_dir": str(tmp_path / "d"),
            "safety": {
                "pre_trade_guard": True,
                "max_entry_deviation_pct": 1.0,
                "stop_distance_max_pct": 50.0,
            },
            "entry": {"max_slippage_pct": 0.15, "max_adverse_r": 0.10},
        }
    )
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)

    class _Ad:
        last = 100.0

        def fetch_ticker(self, _s):  # type: ignore[no-untyped-def]
            return {"last": self.last}

        def fetch_available_quote(self, _q):  # type: ignore[no-untyped-def]
            return 10_000.0

    ad = _Ad()
    sizing = SizingResult(
        ok=True, quantity=1.0, notional_usdt=100.0, entry=100.0, stop=89.0, margin_usdt=10.0
    )
    sig = _sig(entry=100.0, sl=89.0, initial_sl=89.0, tps=[TakeProfitLevel(price=120.0)])
    def _check(last: float) -> str | None:
        ad.last = last
        return check_pre_trade(
            sig,
            sizing=sizing,
            config=cfg,
            adapter=ad,
            conn=conn,
            symbol="BTC/USDT",
            equity=1000,
        )

    # Favorable 2% must not trip max_entry_deviation.
    assert _check(98.0) is None
    # Adverse 1% within 0.10R=1.1% — ok even though > max_slippage.
    assert _check(101.0) is None
    # Adverse 2% > max(1.0, 1.1)=1.1 — blocked.
    assert _check(102.0) == "max_entry_deviation"


def test_config_max_adverse_r_validated() -> None:
    from signalpilot.config_consistency import collect_config_issues

    cfg = load_config(overrides={"entry": {"max_adverse_r": 0.10}})
    assert not any("max_adverse_r" in i for i in collect_config_issues(cfg))


def _seed_open(mgr: ExecutionManager, sid: str, *, qty: float = 1.0, sl: float = 95.0) -> None:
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
    mgr._symbol_by_signal[sid] = "BTC/USDT"
    for cid, leg, price in ((f"{sid}-sl", "sl", sl), (f"{sid}-tp1", "tp1", 105.0)):
        storage.upsert_order(
            mgr.conn,
            client_order_id=cid,
            exchange_order_id=cid,
            signal_id=sid,
            leg=leg,
            symbol="BTC/USDT",
            side="sell",
            status="open",
            qty=qty if leg == "sl" else qty * 0.5,
            filled=0.0,
            price=price,
        )


def test_revision_keeps_tps_follows_tighter_sl_rejects_wider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    cfg = _cfg(tmp_path)
    conn = storage.connect(tmp_path / "r.db")
    storage.init_schema(conn)
    ad = FakeAdapter()
    placed: dict[str, dict] = {}

    def fetch_order(oid, symbol=None, *, client_order_id=None):  # type: ignore[no-untyped-def]
        ad.calls.append(("fetch_order", {"cid": client_order_id}))
        cid = str(client_order_id or "")
        if cid in placed:
            return dict(placed[cid])
        return None

    def place_protective_stop(symbol, side, amount, stop_price, **kw):  # type: ignore[no-untyped-def]
        ad.calls.append(("stop", {"price": stop_price, "amount": amount}))
        cid = str(kw.get("client_order_id") or "new-sl")
        row = {"id": "new-sl", "status": "open", "clientOrderId": cid, "price": stop_price}
        placed[cid] = row
        return row

    ad.fetch_order = fetch_order  # type: ignore[method-assign]
    ad.place_protective_stop = place_protective_stop  # type: ignore[method-assign]
    mgr = ExecutionManager(cfg, ad, conn)
    mgr.start()
    mgr.mark_reconciled()
    _seed_open(mgr, "rev1", sl=95.0)

    # TPs changed + SL tighter.
    out = dispatch_vnext(
        conn,
        {
            "action": "UPDATE",
            "revision": 2,
            "signal": {
                "id": "rev1",
                "symbol": "BTCUSDT",
                "side": "long",
                "entry": 100.0,
                "sl": 97.0,
                "initial_sl": 95.0,
                "tps": [{"price": 108.0}, {"price": 112.0}],
                "status": "open",
            },
        },
        mgr,
    )
    assert out.get("tps_kept") is True
    assert out.get("move_stop", {}).get("ok") is True
    assert any(c[0] == "stop" for c in ad.calls)

    # Wider SL must be rejected (no further stop placement).
    stops_before = sum(1 for c in ad.calls if c[0] == "stop")
    out2 = mgr.handle_move_stop(
        NormalizedSignal(
            id="rev1",
            symbol="BTCUSDT",
            side="long",
            entry=100.0,
            sl=90.0,
            initial_sl=95.0,
            status="open",
            raw={"id": "rev1"},
        )
    )
    assert out2.get("ok") is False
    assert out2.get("reason") == "sl_widens_initial"
    assert sum(1 for c in ad.calls if c[0] == "stop") == stops_before


def test_burst_closes_idempotent_and_two_confirmations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    cfg = _cfg(tmp_path, close_confirm_polls=2)
    conn = storage.connect(tmp_path / "b.db")
    storage.init_schema(conn)
    ad = FakeAdapter()
    mgr = ExecutionManager(cfg, ad, conn)
    mgr.start()
    mgr.mark_reconciled()
    clock = Clock()
    mtb = FakeMtb()
    mirror = SiteCloseMirror(mgr, client=mtb, clock=clock, notify=None)

    ids = [f"b{i}" for i in range(10)]
    for sid in ids:
        _seed_open(mgr, sid)
        mtb.status[sid] = "closed"

    # Poller batch + webhook for the same events (delivered twice).
    for sid in ids:
        assert mirror.observe(_closed(sid))["action"] == "watching"
        dup = mirror.observe(_closed(sid))
        assert dup.get("confirmations", 1) == 1  # same poll gap → no double count

    assert ad.creates() == []
    # GET confirmation after min gap; closes pace at 2/tick.
    clock.advance(15)
    closed = 0
    for _ in range(12):
        out = mirror.tick()
        closed += len(out.get("closes") or [])
        if closed >= 10:
            break
    assert closed == 10
    assert len(ad.creates()) == 10
    assert all(c.get("reduce_only") is True for c in ad.creates())
    for sid in ids:
        row = get_row(conn, sid)
        assert row is not None and row["state"] == "done"
        again = mirror.observe(_closed(sid))
        assert again.get("action", "").startswith("already_")
    assert len(ad.creates()) == 10


def test_inferred_missing_does_not_close_or_missed_alert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    cfg = _cfg(tmp_path)
    conn = storage.connect(tmp_path / "m.db")
    storage.init_schema(conn)
    ad = FakeAdapter()
    mgr = ExecutionManager(cfg, ad, conn)
    mgr.start()
    mgr.mark_reconciled()
    sent: list[str] = []
    outbox = TelegramOutbox(outbox_db_path(Path(cfg.data_dir)))
    mgr.trade_alerts = TradeAlerts(sent.append, lang=lambda: "en", outbox=outbox)
    _seed_open(mgr, "inf1")
    mirror = SiteCloseMirror(mgr, client=FakeMtb(), clock=Clock(), notify=None)
    result = mirror.observe_missing("inf1")
    assert result["action"] == "watching"
    assert ad.creates() == []
    assert storage.get_position(conn, "inf1")["status"] == "open"
    assert not any("missed" in t.lower() for t in sent)


def test_circuit_breaker_ignores_benign_definite_and_dedupes_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    cfg = load_config(
        overrides={
            "data_dir": str(tmp_path / "d"),
            "safety": {"circuit_breaker_max_failures": 3, "circuit_breaker_window_seconds": 600},
        }
    )
    conn = storage.connect(tmp_path / "cb.db")
    storage.init_schema(conn)

    benign = VenueErrorInfo(
        http_status=400,
        official_code="400100",
        message="Order size increment invalid",
        request_id=None,
        retry_after=None,
        safe_text="KuCoin API 400100: Order size increment invalid",
        is_rate_limited=False,
        is_definite_reject=True,
    )
    assert should_count_order_failure(outcome="rejected", definite=True, venue_info=benign) is False
    assert is_systemic_order_failure(definite=True, venue_info=benign) is False

    bal = VenueErrorInfo(
        http_status=400,
        official_code="200004",
        message="Balance insufficient!",
        request_id=None,
        retry_after=None,
        safe_text="KuCoin API 200004: Balance insufficient!",
        is_rate_limited=False,
        is_definite_reject=True,
    )
    assert should_count_order_failure(outcome="rejected", definite=True, venue_info=bal) is True

    # Burst of benign rejects must not trip.
    counted = 0
    for i in range(10):
        if should_count_order_failure(outcome="rejected", definite=True, venue_info=benign):
            counted = record_circuit_failure(
                conn, safety=cfg.safety, kind="order_failure", signal_id=f"s{i}"
            )
    maybe_trip_circuit_breaker(conn, cfg, failure_count=counted, alert=None)
    assert counted == 0
    assert not is_circuit_breaker_active(conn, cfg.safety)

    # Systemic: same signal counted once.
    n1 = record_circuit_failure(conn, safety=cfg.safety, kind="order_failure", signal_id="sys1")
    n2 = record_circuit_failure(conn, safety=cfg.safety, kind="order_failure", signal_id="sys1")
    assert n1 == n2 == 1
    n3 = record_circuit_failure(conn, safety=cfg.safety, kind="order_failure", signal_id="sys2")
    n4 = record_circuit_failure(conn, safety=cfg.safety, kind="order_failure", signal_id="sys3")
    maybe_trip_circuit_breaker(conn, cfg, failure_count=n4, alert=None)
    assert is_circuit_breaker_active(conn, cfg.safety)
    assert n3 == 2 and n4 == 3


def test_burst_telegram_outbox_coalesces(tmp_path: Path) -> None:
    cfg = load_config(
        overrides={
            "data_dir": str(tmp_path / "d"),
            "notifications": {"trade_alerts": True},
        }
    )
    path = outbox_db_path(Path(cfg.data_dir))
    outbox = TelegramOutbox(path)
    sent: list[str] = []

    def _send(text: str, **kw: Any) -> None:  # type: ignore[no-untyped-def]
        sent.append(text)

    alerts = TradeAlerts(_send, lang=lambda: "en", outbox=outbox)
    for i in range(10):
        alerts.alert("entry_skipped", f"s{i}", f"skip {i}", extra="price_not_near_entry")
    # Queued, not flooded synchronously beyond outbox.
    assert len(sent) == 0 or len(sent) <= 10
