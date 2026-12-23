"""End-to-end replay of recorded MyTraderBot payloads through ExecutionManager.

Root cause of the market_type_mismatch replay failures (fixture drift, not mapper
or gate bugs):

- ``tests/fixtures/mtb_recorded_signals.jsonl`` is a historical capture. Every
  row is stamped ``market_type: "spot"`` by upstream MTB classification at
  record time.
- ``normalize_signal`` copies that stamp unchanged (``spot`` stays ``spot``).
- This harness configures ``exchange.market_type: usdt_swap`` (KuCoin futures
  paper: scaled contracts, reduce-only). The production gate in
  ``ExecutionManager.handle_signal_opened`` correctly refuses spot vs
  usdt_swap.

Positive lifecycle replay therefore uses an in-memory compatible view whose
``market_type`` matches the configured exchange. The recorded jsonl is left
untouched and is the incompatible negative fixture: those original stamps must
still be rejected as ``market_type_mismatch``.
"""

from __future__ import annotations

import json
import math
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from signalpilot.config import load_config
from signalpilot.exchange.adapter import MarketInfo
from signalpilot.exchange.paper import PaperBroker
from signalpilot.execution.idempotency import make_client_order_id
from signalpilot.execution.manager import ExecutionManager, signal_to_ccxt_symbol
from signalpilot.signals.models import NormalizedSignal, normalize_signal
from signalpilot.storage import db as storage

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "mtb_recorded_signals.jsonl"
# Matches ``_make_env`` exchange.market_type. Historical jsonl rows stay ``spot``.
_REPLAY_MARKET_TYPE = "usdt_swap"

# KuCoin usdt_swap-ish defaults. Tiny coins use a 1000× venue contract.
_SCALED = {
    "BONK/USDT": ("1000BONK/USDT", 1000.0),
    "PEPE/USDT": ("1000PEPE/USDT", 1000.0),
}

_MARKET_HINTS: dict[str, dict[str, float]] = {
    "ETHFI/USDT": {"amount_step": 1.0, "price_step": 0.0001, "multiplier": 1.0},
    "ZEC/USDT": {"amount_step": 1.0, "price_step": 0.01, "multiplier": 0.1},
    "NEAR/USDT": {"amount_step": 1.0, "price_step": 0.001, "multiplier": 1.0},
    "RUNE/USDT": {"amount_step": 1.0, "price_step": 0.0001, "multiplier": 1.0},
    "WIF/USDT": {"amount_step": 1.0, "price_step": 0.0001, "multiplier": 1.0},
    "DOGE/USDT": {"amount_step": 1.0, "price_step": 0.00001, "multiplier": 10.0},
    "DOT/USDT": {"amount_step": 1.0, "price_step": 0.001, "multiplier": 1.0},
    "FET/USDT": {"amount_step": 1.0, "price_step": 0.0001, "multiplier": 1.0},
    "IMX/USDT": {"amount_step": 1.0, "price_step": 0.0001, "multiplier": 1.0},
    "LINK/USDT": {"amount_step": 1.0, "price_step": 0.001, "multiplier": 0.1},
    "LTC/USDT": {"amount_step": 1.0, "price_step": 0.01, "multiplier": 0.1},
    "RAY/USDT": {"amount_step": 1.0, "price_step": 0.0001, "multiplier": 1.0},
    "RENDER/USDT": {"amount_step": 1.0, "price_step": 0.0001, "multiplier": 1.0},
    "SUI/USDT": {"amount_step": 1.0, "price_step": 0.0001, "multiplier": 1.0},
    "VET/USDT": {"amount_step": 1.0, "price_step": 0.000001, "multiplier": 100.0},
    "WLD/USDT": {"amount_step": 1.0, "price_step": 0.0001, "multiplier": 1.0},
    "XRP/USDT": {"amount_step": 1.0, "price_step": 0.0001, "multiplier": 10.0},
    "1000BONK/USDT": {"amount_step": 1.0, "price_step": 0.000001, "multiplier": 1000.0},
    "1000PEPE/USDT": {"amount_step": 1.0, "price_step": 0.000001, "multiplier": 1000.0},
}


class ReplayPaperBroker(PaperBroker):
    """Paper broker with KuCoin-like scaled-contract mapping for tiny coins."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._scaled_map = dict(_SCALED)

    def scaled_contract_for(self, symbol: str) -> tuple[str, float] | None:
        if symbol in self._markets:
            return None
        return self._scaled_map.get(symbol)


def _load_payloads() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with FIXTURE.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            rows.append(json.loads(line))
    assert len(rows) == 23, f"expected 23 recorded signals, got {len(rows)}"
    return rows


def _stamp_market_type(payload: dict[str, Any], market_type: str) -> dict[str, Any]:
    """In-memory copy; never writes back to the recorded jsonl."""
    raw = dict(payload)
    raw["market_type"] = market_type
    if isinstance(raw.get("raw"), dict):
        nested = dict(raw["raw"])
        nested["market_type"] = market_type
        raw["raw"] = nested
    return raw


def _positive_replay_payloads() -> list[dict[str, Any]]:
    """Compatible fixtures: recorded prices/ids with market_type matching the harness."""
    return [_stamp_market_type(p, _REPLAY_MARKET_TYPE) for p in _load_payloads()]


def _fresh_signal(
    payload: dict[str, Any], *, align_market_type: bool = True
) -> NormalizedSignal:
    raw = dict(payload)
    # Keep recorded prices/ids; only refresh timestamps so age gates do not bite.
    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    raw["created_at"] = now
    raw["updated_at"] = now
    if isinstance(raw.get("raw"), dict):
        nested = dict(raw["raw"])
        nested["created_at"] = now
        nested["updated_at"] = now
        raw["raw"] = nested
    if align_market_type:
        raw = _stamp_market_type(raw, _REPLAY_MARKET_TYPE)
    sig = normalize_signal(raw)
    assert sig is not None
    return sig


def _seed_markets(broker: ReplayPaperBroker, symbols: set[str]) -> None:
    for sym in symbols:
        venue = sym
        if sym in _SCALED:
            venue, _factor = _SCALED[sym]
        hint = _MARKET_HINTS.get(venue) or {
            "amount_step": 1.0,
            "price_step": 0.0001,
            "multiplier": 1.0,
        }
        info = broker.seed_market(
            venue,
            amount_step=float(hint["amount_step"]),
            price_step=float(hint["price_step"]),
            min_amount=float(hint["amount_step"]),
            min_cost=0.0,
        )
        broker._markets[venue] = replace(
            info,
            contract_multiplier=float(hint["multiplier"]),
            amount_increment=str(hint["amount_step"]),
            price_increment=str(hint["price_step"]),
        )


def _venue_symbol(sig: NormalizedSignal) -> str:
    local = signal_to_ccxt_symbol(sig.symbol) or str(sig.symbol)
    if local in _SCALED:
        return _SCALED[local][0]
    return local


def _force_near_entry(broker: ReplayPaperBroker, sig: NormalizedSignal) -> str:
    venue = _venue_symbol(sig)
    px = float(sig.entry or 0.0)
    assert px > 0
    local = signal_to_ccxt_symbol(sig.symbol) or str(sig.symbol or "")
    if local in _SCALED:
        _venue, factor = _SCALED[local]
        px = px * float(factor)
    broker.set_ticker(venue, last=px, bid=px * 0.9999, ask=px * 1.0001)
    return venue


def _is_int_lot(amount: float, step: float) -> bool:
    if amount <= 0:
        return False
    if step <= 0:
        return True
    units = amount / step
    return abs(units - round(units)) <= 1e-9


def _is_tick_multiple(price: float, step: float) -> bool:
    if step <= 0 or price <= 0:
        return price > 0
    units = price / step
    return abs(units - round(units)) <= 1e-6


def _entry_orders(conn: Any, signal_id: str) -> list[dict[str, Any]]:
    rows = []
    cur = conn.execute("SELECT * FROM orders WHERE signal_id = ?", (signal_id,))
    for row in cur.fetchall():
        leg = str(row["leg"] or "").lower()
        if leg == "entry" or leg.startswith("entry"):
            rows.append(dict(row))
    return rows


def _live_reduce_only_sl(
    broker: ReplayPaperBroker, *, symbol: str, side: str
) -> list[dict[str, Any]]:
    close_side = "sell" if side == "long" else "buy"
    out: list[dict[str, Any]] = []
    for order in broker.fetch_open_orders(symbol):
        if not order.get("reduceOnly"):
            continue
        if str(order.get("side") or "").lower() != close_side:
            continue
        params = order.get("params") or {}
        if not (params.get("stop") or params.get("stopPrice") is not None):
            continue
        if str(order.get("status") or "").lower() != "open":
            continue
        out.append(order)
    return out


def _assert_invariants(
    mgr: ExecutionManager,
    broker: ReplayPaperBroker,
    *,
    signal_id: str | None = None,
) -> None:
    equity = float(broker.fetch_balance_quote("USDT"))
    cap = float(mgr.config.safety.max_total_notional_x_equity) * max(equity, 1.0)
    open_notional = 0.0

    for pos in storage.list_open_positions(mgr.conn):
        sid = str(pos.get("signal_id") or "")
        sym = str(pos.get("symbol") or "")
        side = str(pos.get("side") or "")
        qty = float(pos.get("qty") or 0.0)
        if qty <= 0:
            continue
        entry_px = float(pos.get("entry_price") or 0.0)
        info = broker._markets.get(sym) or MarketInfo(symbol=sym, base="X", quote="USDT")
        # Paper sizes are already in base; notional is qty * mark (no extra multiplier).
        open_notional += abs(qty) * max(entry_px, 0.0)

        entries = _entry_orders(mgr.conn, sid)
        # At most one live/historical entry row identity per client-order namespace;
        # never two distinct open entry legs for one signal.
        open_entries = [
            e
            for e in entries
            if str(e.get("status") or "").lower() in ("open", "partial", "new", "created")
        ]
        assert len(open_entries) <= 1, (sid, open_entries)

        stops = _live_reduce_only_sl(broker, symbol=sym, side=side)
        assert len(stops) == 1, f"{sid} expected exactly one live SL, got {len(stops)}"
        stop_qty = float(stops[0].get("amount") or 0.0)
        step = float(info.amount_step or 1.0)
        # Cover position (paper stores base size; stop amount is lot-stepped).
        assert stop_qty + 1e-9 >= qty or abs(stop_qty - qty) <= step + 1e-9

    assert open_notional <= cap + 1e-6, (open_notional, cap)

    for order in broker.account.orders.values():
        sym = str(order.get("symbol") or "")
        info = broker._markets.get(sym)
        if info is None:
            continue
        amt = float(order.get("amount") or 0.0)
        if amt <= 0:
            continue
        step = float(info.amount_step or 1.0)
        assert _is_int_lot(amt, step), (sym, amt, step, order.get("id"))
        px = order.get("price")
        if px is not None:
            assert _is_tick_multiple(float(px), float(info.price_step or 0.0)), (
                sym,
                px,
                info.price_step,
            )

    # Flat signals: no leftover protective venue orders for that symbol/signal.
    if signal_id is not None:
        pos = storage.get_position(mgr.conn, signal_id)
        if pos is None or float(pos.get("qty") or 0.0) <= 0:
            sym = str((pos or {}).get("symbol") or "")
            if sym:
                prot = [
                    o
                    for o in broker.fetch_open_orders(sym)
                    if o.get("reduceOnly")
                    and (
                        (o.get("params") or {}).get("stop")
                        or (o.get("params") or {}).get("tp")
                        or (o.get("params") or {}).get("stopPrice") is not None
                        or (o.get("params") or {}).get("takeProfitPrice") is not None
                    )
                ]
                assert not prot, (signal_id, prot)


def _make_env(tmp_path: Path) -> tuple[ExecutionManager, ReplayPaperBroker, Any]:
    cfg = load_config(
        overrides={
            "mode": "paper",
            "data_dir": str(tmp_path / "data"),
            # 1x so wide recorded stops stay inside the liquidation gate.
            "leverage": 1,
            "entry": {"type": "market", "max_slippage_pct": 5.0, "unfilled_timeout_seconds": 1800},
            "sl": {"move_to_breakeven_after_tp": 1},
            "tp": {"split": "even"},
            "signals": {
                "max_age_seconds": 0,
                "follow_api": True,
                "drop_paper_or_inactive": True,
                "require_sl": True,
                "require_at_least_one_tp": True,
                "strategy_deny": [],
            },
            "risk": {
                "max_concurrent_positions": 50,
                "max_positions_per_symbol": 5,
                "max_positions_per_strategy": 50,
                "max_entries_per_hour": 500,
                "max_correlated_alts": 50,
                "max_portfolio_risk_pct": 100.0,
                "max_stop_distance_pct": 50.0,
                # usdt_swap uses the swap-specific cap (default 15%); recorded
                # WIF stops are ~16%. Keep the same 50% replay envelope.
                "max_stop_distance_pct_usdt_swap": 50.0,
                "losing_streak_limit": 500,
            },
            "safety": {
                "pre_trade_guard": True,
                "max_entry_deviation_pct": 5.0,
                "max_total_notional_x_equity": 10.0,
                "entry_grace_seconds": 90.0,
                "venue_stop_audit": True,
                "stop_distance_max_pct": 50.0,
                "stop_distance_max_pct_usdt_swap": 50.0,
            },
            "exits": {"honor_site_close": True, "close_confirm_polls": 1},
            "recovery": {"block_entries_until_reconciled": False},
            "exchange": {"name": "kucoin", "market_type": "usdt_swap"},
        }
    )
    conn = storage.connect(tmp_path / "replay.db")
    storage.init_schema(conn)
    broker = ReplayPaperBroker(starting_balance_usdt=50_000.0, max_slippage_pct=5.0)
    broker.connect()
    payloads = _positive_replay_payloads()
    locals_ = {
        signal_to_ccxt_symbol(str(p.get("symbol") or "")) or str(p.get("symbol") or "")
        for p in payloads
    }
    _seed_markets(broker, locals_)
    mgr = ExecutionManager(cfg, broker, conn)
    mgr.mark_reconciled()
    mgr.start()
    return mgr, broker, conn


def _simulate_tp1(
    mgr: ExecutionManager, broker: ReplayPaperBroker, sig: NormalizedSignal
) -> None:
    sid = sig.id
    pos = storage.get_position(mgr.conn, sid)
    assert pos is not None and float(pos.get("qty") or 0.0) > 0
    sym = str(pos["symbol"])
    before = float(pos["qty"])
    tp_row = next(
        (
            o
            for o in storage.list_open_orders(mgr.conn)
            if o.get("signal_id") == sid and str(o.get("leg") or "").lower() == "tp1"
        ),
        None,
    )
    assert tp_row is not None, "expected open tp1 leg"
    fill_qty = min(before, float(tp_row.get("qty") or 0.0))
    assert fill_qty > 0
    after = max(0.0, before - fill_qty)

    # Venue: shrink position and mark the TP order done.
    venue_pos = broker.account.positions.get(sym)
    if venue_pos is not None:
        sign = 1.0 if float(venue_pos.get("size") or 0.0) >= 0 else -1.0
        venue_pos["size"] = sign * after
    for order in broker.account.orders.values():
        if order.get("clientOrderId") == tp_row.get("client_order_id"):
            order["status"] = "closed"
            order["filled"] = fill_qty
            order["remaining"] = 0.0
            break
    storage.upsert_order(
        mgr.conn,
        client_order_id=str(tp_row["client_order_id"]),
        exchange_order_id=tp_row.get("exchange_order_id"),
        signal_id=sid,
        leg="tp1",
        symbol=sym,
        side=tp_row.get("side"),
        status="filled",
        qty=float(tp_row.get("qty") or fill_qty),
        filled=fill_qty,
        price=tp_row.get("price"),
    )
    if after <= 1e-12:
        # Full TP (e.g. single-lot collapse): mirror fill_monitor flat path.
        mgr._close_signal_flat(sid, sym, reason="tp1")
        return
    storage.upsert_position(
        mgr.conn,
        signal_id=sid,
        symbol=sym,
        side=pos.get("side"),
        qty=after,
        entry_price=pos.get("entry_price"),
        status="open",
        has_stop=bool(pos.get("has_stop")),
    )
    mgr.on_tp_executed(sid, 1, filled_qty=fill_qty, position_qty_before=before)
    rem_pos = storage.get_position(mgr.conn, sid)
    if rem_pos and float(rem_pos.get("qty") or 0.0) > 0:
        mgr._resize_protection(
            sid,
            sym,
            str(rem_pos.get("side") or sig.side or ""),
            float(rem_pos["qty"]),
        )


def _moved_sl(sig: NormalizedSignal) -> float:
    assert sig.entry is not None and sig.sl is not None
    # Nudge SL slightly toward entry (still on the correct side).
    if sig.side == "short":
        return float(sig.sl) * 0.995
    return float(sig.sl) * 1.005


def _lifecycle_one(
    mgr: ExecutionManager,
    broker: ReplayPaperBroker,
    payload: dict[str, Any],
    *,
    assert_after_each: bool = True,
) -> NormalizedSignal:
    sig = _fresh_signal(payload)
    _force_near_entry(broker, sig)
    opened = mgr.handle_signal_opened(sig)
    assert opened.get("ok") is True, (sig.id, opened)
    if assert_after_each:
        _assert_invariants(mgr, broker, signal_id=sig.id)

    # Duplicate open while live must not create a second entry.
    dup = mgr.handle_signal_opened(sig)
    assert dup.get("reason") in ("already_placed", "already_open") or dup.get("ok") is False
    assert len(_entry_orders(mgr.conn, sig.id)) <= 1
    if assert_after_each:
        _assert_invariants(mgr, broker, signal_id=sig.id)

    # Mode-absent / legacy_single_tp: TP1 is 100% — position should be flat after fill.
    tp_legs_before = [
        o
        for o in storage.list_open_orders(mgr.conn)
        if o.get("signal_id") == sig.id and str(o.get("leg") or "").lower().startswith("tp")
    ]
    assert len(tp_legs_before) == 1, (sig.id, [o.get("leg") for o in tp_legs_before])
    _simulate_tp1(mgr, broker, sig)
    if assert_after_each:
        _assert_invariants(mgr, broker, signal_id=sig.id)

    pos_after_tp = storage.get_position(mgr.conn, sig.id)
    still_open = (
        pos_after_tp is not None and float(pos_after_tp.get("qty") or 0.0) > 0
    )
    # Production MTB closes 100% at tp1; remainder path is only for multi-TP modes.
    if still_open:
        move_sig = sig.model_copy(update={"sl": _moved_sl(sig)})
        moved = mgr.handle_move_stop(move_sig)
        assert moved.get("ok") is True, (sig.id, moved)
        if assert_after_each:
            _assert_invariants(mgr, broker, signal_id=sig.id)

        closed = mgr.handle_site_close(
            sig.model_copy(update={"status": "closed", "close_reason": "replay_close"}),
            force=True,
        )
        assert closed.get("ok") is True, (sig.id, closed)
        if assert_after_each:
            _assert_invariants(mgr, broker, signal_id=sig.id)
    else:
        # Site close after our TP1: recorded as no_exposure / already flat.
        closed = mgr.handle_site_close(
            sig.model_copy(update={"status": "closed", "close_reason": "tp1"}),
            force=True,
        )
        assert closed.get("ok") is True, (sig.id, closed)
    return sig


def test_mtb_recorded_signals_replay_lifecycle(tmp_path: Path) -> None:
    mgr, broker, conn = _make_env(tmp_path)
    payloads = _positive_replay_payloads()
    # Include a 1000× scaled symbol and a tiny-price coin explicitly.
    symbols = {str(p["symbol"]) for p in payloads}
    assert "BONK/USDT" in symbols
    assert "PEPE/USDT" in symbols
    assert "VET/USDT" in symbols

    for payload in payloads:
        _lifecycle_one(mgr, broker, payload)

    # Final: no open positions / protective leftovers.
    assert storage.list_open_positions(conn) == []
    for order in broker.fetch_open_orders():
        assert not order.get("reduceOnly"), order
    conn.close()


def test_mtb_replay_duplicate_and_restart_no_double_entry(tmp_path: Path) -> None:
    mgr, broker, conn = _make_env(tmp_path)
    payload = next(p for p in _positive_replay_payloads() if p["symbol"] == "NEAR/USDT")
    sig = _fresh_signal(payload)
    _force_near_entry(broker, sig)
    assert mgr.handle_signal_opened(sig).get("ok") is True
    cid = make_client_order_id(sig.id, "entry", 0)
    assert storage.get_order_by_client_id(conn, cid) is not None

    # Same payload again.
    again = mgr.handle_signal_opened(sig)
    assert again.get("reason") in ("already_placed", "already_open") or again.get("ok") is False
    entries = _entry_orders(conn, sig.id)
    assert len(entries) == 1

    # Simulated restart: new manager, same sqlite + venue state.
    db_path = tmp_path / "replay.db"
    conn.close()
    conn2 = storage.connect(db_path)
    storage.init_schema(conn2)
    broker2 = ReplayPaperBroker(starting_balance_usdt=50_000.0, max_slippage_pct=5.0)
    broker2.connect()
    broker2._markets = dict(broker._markets)
    broker2.account = broker.account
    broker2._scaled_map = dict(broker._scaled_map)
    cfg = mgr.config
    mgr2 = ExecutionManager(cfg, broker2, conn2)
    mgr2.rehydrate_risk_book()
    mgr2.mark_reconciled()
    mgr2.start()
    restarted = mgr2.handle_signal_opened(sig)
    reason = restarted.get("reason")
    assert reason in ("already_placed", "already_open") or restarted.get("ok") is False
    assert len(_entry_orders(conn2, sig.id)) == 1
    _assert_invariants(mgr2, broker2, signal_id=sig.id)
    conn2.close()


def test_fixture_has_twenty_three_unique_ids() -> None:
    payloads = _load_payloads()
    ids = [str(p["id"]) for p in payloads]
    assert len(ids) == len(set(ids))
    tiny = any(
        math.isclose(float(p["entry"]), 2.154e-6, rel_tol=0, abs_tol=1e-12)
        for p in payloads
    )
    assert tiny
    # Historical capture: upstream classified every recorded row as spot.
    assert {str(p.get("market_type") or "") for p in payloads} == {"spot"}


def test_recorded_spot_payloads_rejected_on_usdt_swap(tmp_path: Path) -> None:
    """Negative fixtures: original recorded spot stamps must hit the mismatch gate."""
    mgr, broker, conn = _make_env(tmp_path)
    for payload in _load_payloads():
        sig = _fresh_signal(payload, align_market_type=False)
        assert sig.market_type == "spot"
        _force_near_entry(broker, sig)
        opened = mgr.handle_signal_opened(sig)
        assert opened == {"ok": False, "reason": "market_type_mismatch"}, (sig.id, opened)
        assert storage.get_position(conn, sig.id) is None
    conn.close()


def test_updated_at_only_bump_stream_zero_actions_zero_alerts(tmp_path: Path) -> None:
    """MTB bumps updated_at every tracker pass — must not edit orders or alert."""
    mgr, broker, conn = _make_env(tmp_path)
    payload = next(p for p in _positive_replay_payloads() if p["symbol"] == "NEAR/USDT")
    sig = _fresh_signal(payload)
    _force_near_entry(broker, sig)
    assert mgr.handle_signal_opened(sig).get("ok") is True
    # Warm one update so working SL matches payload SL (MTB never revises after that).
    warm = mgr.handle_signal_update(sig)
    assert warm.get("ok") is True
    orders_before = sorted(
        (o.get("client_order_id"), o.get("status"), o.get("price"), o.get("qty"))
        for o in storage.list_open_orders(conn)
        if o.get("signal_id") == sig.id
    )
    sent: list[str] = []

    class _Alerts:
        def alert(self, *a, **k):  # type: ignore[no-untyped-def]
            sent.append(str(a))

        def tp_hit(self, **k):  # type: ignore[no-untyped-def]
            sent.append("tp")

    mgr.trade_alerts = _Alerts()  # type: ignore[assignment]
    from signalpilot.signals.poller import SignalPoller

    events: list[Any] = []
    poller = SignalPoller(None, conn, mgr.config, on_event=events.append)  # type: ignore[arg-type]
    poller.refresh_truncated = False
    storage.upsert_processed(
        conn,
        signal_id=sig.id,
        status="open",
        raw_hash=sig.raw_hash(),
        symbol=sig.symbol,
        side=sig.side,
        clear_skip=True,
    )
    for i in range(5):
        bumped = dict(sig.raw)
        bumped["updated_at"] = f"2026-12-03T12:0{i}:00+00:00"
        bumped["rank"] = 10 + i
        stream = sig.model_copy(
            update={
                "updated_at": datetime.fromisoformat(bumped["updated_at"]),
                "rank": 10 + i,
                "raw": bumped,
            }
        )
        batch = poller.process_signal(stream)
        assert batch == [], batch
        upd = mgr.handle_signal_update(stream)
        assert upd.get("ok") is True
        assert (upd.get("move_stop") or {}).get("reason") == "sl_unchanged"
    orders_after = sorted(
        (o.get("client_order_id"), o.get("status"), o.get("price"), o.get("qty"))
        for o in storage.list_open_orders(conn)
        if o.get("signal_id") == sig.id
    )
    assert orders_after == orders_before
    assert sent == []
    assert not any(e.kind == "SignalUpdated" for e in events)
    conn.close()


def test_be_move_then_be_stop_close_replay(tmp_path: Path) -> None:
    """BE revision: place-before-cancel, idle bump, loosen ignored, be_stop close."""
    mgr, broker, conn = _make_env(tmp_path)
    payload = next(p for p in _positive_replay_payloads() if p["symbol"] == "NEAR/USDT")
    sig = _fresh_signal(payload)
    _force_near_entry(broker, sig)
    assert mgr.handle_signal_opened(sig).get("ok") is True
    pos = storage.get_position(conn, sig.id)
    assert pos and float(pos["qty"]) > 0
    entry = float(pos.get("entry_price") or sig.entry or 0.0)
    assert entry > 0
    old_sl_rows = [
        o
        for o in storage.list_open_orders(conn)
        if o.get("signal_id") == sig.id and str(o.get("leg") or "").lower() == "sl"
    ]
    assert len(old_sl_rows) == 1
    old_cid = str(old_sl_rows[0]["client_order_id"])
    old_px = float(old_sl_rows[0]["price"])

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
            sent.append(f"position_closed|{k.get('reason')}")

    mgr.trade_alerts = _Alerts()  # type: ignore[assignment]

    be_raw = dict(sig.raw)
    be_raw.update(
        {
            "sl": entry,
            "stop_moved_to_be": True,
            "sl_updated_at": "2026-12-03T12:30:00+00:00",
            "updated_at": "2026-12-03T12:30:00+00:00",
        }
    )
    be_sig = sig.model_copy(
        update={
            "sl": entry,
            "stop_moved_to_be": True,
            "sl_updated_at": datetime.fromisoformat("2026-12-03T12:30:00+00:00"),
            "updated_at": datetime.fromisoformat("2026-12-03T12:30:00+00:00"),
            "raw": be_raw,
        }
    )
    venue_calls: list[str] = []
    _orig_place = broker.place_protective_stop
    _orig_cancel = broker.cancel_order

    def _place(*a: Any, **k: Any) -> Any:
        venue_calls.append("place_stop")
        return _orig_place(*a, **k)

    def _cancel(*a: Any, **k: Any) -> Any:
        venue_calls.append("cancel_order")
        return _orig_cancel(*a, **k)

    broker.place_protective_stop = _place  # type: ignore[method-assign]
    broker.cancel_order = _cancel  # type: ignore[method-assign]

    moved = mgr.handle_move_stop(be_sig)
    assert moved.get("ok") is True, moved
    assert moved.get("breakeven") is True
    assert "place_stop" in venue_calls and "cancel_order" in venue_calls
    assert venue_calls.index("place_stop") < venue_calls.index("cancel_order")
    live_sl = [
        o
        for o in storage.list_open_orders(conn)
        if o.get("signal_id") == sig.id
        and str(o.get("leg") or "").lower() == "sl"
        and str(o.get("status") or "").lower() in ("open", "partial", "submitted")
    ]
    assert len(live_sl) == 1
    assert float(live_sl[0]["price"]) == pytest.approx(entry, rel=0, abs=1e-9)
    assert str(live_sl[0]["client_order_id"]) != old_cid
    assert abs(float(live_sl[0]["qty"]) - float(pos["qty"])) <= 1e-9
    assert len([s for s in sent if s.startswith("sl_moved")]) == 1

    # updated_at-only bump → zero actions.
    bump_raw = dict(be_raw)
    bump_raw["updated_at"] = "2026-12-03T12:31:00+00:00"
    bump = be_sig.model_copy(
        update={
            "updated_at": datetime.fromisoformat(bump_raw["updated_at"]),
            "raw": bump_raw,
        }
    )
    before_sent = list(sent)
    idle = mgr.handle_signal_update(bump)
    assert idle.get("ok") is True
    assert (idle.get("move_stop") or {}).get("reason") == "sl_unchanged"
    assert sent == before_sent

    # Loosen back toward initial_sl (still inside envelope) → ignored.
    mid = (entry + old_px) / 2.0
    loosen_raw = dict(be_raw)
    loosen_raw["sl"] = mid
    loosen_raw["stop_moved_to_be"] = False
    loosen = be_sig.model_copy(update={"sl": mid, "stop_moved_to_be": False, "raw": loosen_raw})
    rejected = mgr.handle_move_stop(loosen)
    assert rejected.get("reason") == "sl_loosens", rejected
    live_after = [
        o
        for o in storage.list_open_orders(conn)
        if o.get("signal_id") == sig.id and str(o.get("leg") or "").lower() == "sl"
        and str(o.get("status") or "").lower() in ("open", "partial", "submitted")
    ]
    assert len(live_after) == 1
    assert float(live_after[0]["price"]) == pytest.approx(entry, rel=0, abs=1e-9)

    closed = mgr.handle_site_close(
        be_sig.model_copy(update={"status": "closed", "close_reason": "be_stop"}),
        force=True,
    )
    assert closed.get("ok") is True
    assert storage.get_position(conn, sig.id) is None or float(
        (storage.get_position(conn, sig.id) or {}).get("qty") or 0
    ) == 0
    assert not any(
        str(o.get("leg") or "").lower() in ("sl", "tp1", "tp2", "tp3")
        and str(o.get("status") or "").lower() in ("open", "partial")
        for o in storage.list_open_orders(conn)
        if o.get("signal_id") == sig.id
    )
    conn.close()
