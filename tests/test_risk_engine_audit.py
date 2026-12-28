"""Section 2 risk-engine audit: policy, reservation, rehydration, snapshots."""

from __future__ import annotations

import math
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from signalpilot.config import SizingConfig, load_config
from signalpilot.execution.manager import ExecutionManager
from signalpilot.risk.limits import OpenPosition, OpenRiskBook
from signalpilot.risk.settings import (
    detect_legacy_risk_conflict,
    load_risk_settings,
    migrate_risk_settings_diff,
    resolve_percent_or_fraction,
)
from signalpilot.risk.sizing import (
    MarketLimits,
    PositionSizer,
    resolve_account_risk_pct,
    size_position,
)
from signalpilot.signals.models import NormalizedSignal
from signalpilot.storage import db as storage

CFG = SizingConfig()
EQUITY = 1000.0


def S(**kw: object):
    return load_risk_settings(**kw)


def sig(**kw: object) -> NormalizedSignal:
    base: dict[str, object] = {
        "id": "sig1",
        "strategy_id": "1",
        "symbol": "BTC/USDT",
        "side": "long",
        "entry": 100.0,
        "sl": 98.0,
        "initial_sl": 98.0,
        "status": "open",
        "created_at": datetime.now(UTC),
    }
    base.update(kw)
    return NormalizedSignal(**base)  # type: ignore[arg-type]


def _seed(book: OpenRiskBook, sid: str, risk: float, *, kind: str = "confirmed") -> None:
    book.add(
        OpenPosition(
            signal_id=sid,
            strategy_id="1",
            initial_qty=1.0,
            remaining_qty=1.0,
            initial_risk_usdt=risk,
            kind=kind,
        )
    )


# --- exact risk proof -------------------------------------------------------------


def test_strict_portfolio_cap_rejects_with_shortfall() -> None:
    sizer = PositionSizer(config=CFG, settings=S(max_total_open_risk_pct=2.0, min_risk_pct=0.25))
    _seed(sizer.book, "open1", 14.0, kind="confirmed")
    _seed(sizer.book, "pend1", 3.0, kind="pending")
    snap = sizer.book.snapshot(equity=EQUITY, max_total_pct=2.0)
    assert snap.budget_usdt == pytest.approx(20.0)
    assert snap.available_usdt == pytest.approx(3.0)
    r = sizer.plan_entry(
        sig(id="req5", account_risk_pct=0.5),
        equity=EQUITY,
        max_portfolio_risk_pct=2.0,
    )
    assert not r.ok
    assert r.reject_reason in {"max_portfolio_risk_pct", "max_total_open_risk"}
    assert r.shortfall_usdt == pytest.approx(2.0, abs=0.05)
    assert "req5" not in sizer.book


def test_paper_reduce_to_fit_caps_at_remaining_including_costs() -> None:
    sizer = PositionSizer(config=CFG, settings=S(max_total_open_risk_pct=2.0, min_risk_pct=0.25))
    _seed(sizer.book, "open1", 14.0, kind="confirmed")
    _seed(sizer.book, "pend1", 3.0, kind="pending")
    r = sizer.plan_entry(
        sig(id="fit", account_risk_pct=0.5),
        equity=EQUITY,
        max_portfolio_risk_pct=2.0,
        reduce_to_fit=True,
        mode="paper",
    )
    assert r.ok, r
    assert r.risk_usdt is not None and r.risk_usdt <= 3.0 + 1e-9
    assert r.reduce_preview_qty is not None
    assert r.quantity is not None and r.quantity <= r.reduce_preview_qty + 1e-12


def test_request_equal_to_remaining_allowed_when_gates_pass() -> None:
    sizer = PositionSizer(config=CFG, settings=S(max_total_open_risk_pct=2.0, min_risk_pct=0.25))
    _seed(sizer.book, "open1", 14.0, kind="confirmed")
    _seed(sizer.book, "pend1", 3.0, kind="pending")
    r = sizer.plan_entry(
        sig(id="req3", account_risk_pct=0.3),
        equity=EQUITY,
        max_portfolio_risk_pct=2.0,
    )
    assert r.ok, r
    assert r.risk_usdt == pytest.approx(3.0)


def test_zero_available_creates_no_reservation() -> None:
    sizer = PositionSizer(config=CFG, settings=S(max_total_open_risk_pct=2.0))
    _seed(sizer.book, "full", 20.0, kind="confirmed")
    r = sizer.plan_entry(
        sig(id="none", account_risk_pct=0.5),
        equity=EQUITY,
        max_portfolio_risk_pct=2.0,
        reduce_to_fit=True,
        mode="paper",
    )
    assert not r.ok
    assert "none" not in sizer.book


def test_reduce_to_fit_disallowed_outside_paper() -> None:
    sizer = PositionSizer(config=CFG, settings=S(max_total_open_risk_pct=2.0, min_risk_pct=0.25))
    _seed(sizer.book, "open1", 18.0)
    r = sizer.plan_entry(
        sig(id="livefit", account_risk_pct=0.5),
        equity=EQUITY,
        max_portfolio_risk_pct=2.0,
        reduce_to_fit=True,
        mode="live",
    )
    assert not r.ok
    assert "livefit" not in sizer.book


# --- hard ceiling, percent/fraction, malformed, min lot, stale equity -------------


@pytest.mark.parametrize("follow_api", [False, True])
def test_user_hard_ceiling_never_exceeded(follow_api: bool) -> None:
    settings = S(hard_max_risk_pct=1.0, max_risk_pct=2.0, default_risk_pct=1.0)
    choice = resolve_account_risk_pct(
        sig(account_risk_pct=5.0),
        settings,
        follow_api=follow_api,
        sizing=SizingConfig(risk_pct=5.0) if follow_api else None,
    )
    assert choice.error is None
    assert choice.pct <= 1.0 + 1e-12
    r = size_position(
        sig(account_risk_pct=5.0),
        equity=10_000.0,
        config=CFG,
        settings=settings,
        follow_api=follow_api,
    )
    assert r.ok
    assert r.account_risk_pct is not None and r.account_risk_pct <= 1.0 + 1e-12
    assert r.risk_usdt is not None and r.risk_usdt <= 10_000.0 * 0.01 + 1e-6


def test_percent_and_fraction_agreement() -> None:
    pct, err = resolve_percent_or_fraction(pct=0.5, frac=0.005)
    assert err is None and pct == pytest.approx(0.5)
    choice = resolve_account_risk_pct(sig(account_risk_pct=0.5, account_risk_frac=0.005), S())
    assert choice.error is None and choice.pct == pytest.approx(0.5)


def test_percent_and_fraction_conflict_rejected() -> None:
    pct, err = resolve_percent_or_fraction(pct=0.5, frac=0.004)
    assert pct is None and err == "account_risk_pct_frac_conflict"
    choice = resolve_account_risk_pct(sig(account_risk_pct=0.5, account_risk_frac=0.004), S())
    assert choice.error == "account_risk_pct_frac_conflict"
    r = size_position(
        sig(account_risk_pct=0.5, account_risk_frac=0.004),
        equity=EQUITY,
        config=CFG,
        settings=S(),
    )
    assert not r.ok and r.reject_reason == "account_risk_pct_frac_conflict"


@pytest.mark.parametrize("bad", [0.0, -1.0, math.nan, math.inf, "nope"])
def test_malformed_explicit_risk_rejected(bad: object) -> None:
    pct, err = resolve_percent_or_fraction(pct=bad, pct_provided=True)
    assert pct is None and err == "invalid_account_risk"


def test_below_min_lot_does_not_bump_risk_up() -> None:
    settings = S(bump_to_min_lot=True, max_risk_pct=1.0, hard_max_risk_pct=1.0)
    r = size_position(
        sig(side="short", entry=1.0, sl=1.05, initial_sl=1.05, account_risk_pct=1.0),
        equity=50.0,
        config=CFG,
        settings=settings,
        limits=MarketLimits(min_amount=10.0, amount_step=1.0),
    )
    assert not r.ok
    assert r.reject_reason in {"BELOW_MIN_LOT", "BELOW_MIN_RISK", "below_min_amount"}


def test_stale_and_unverified_equity_rejected() -> None:
    stale = size_position(
        sig(account_risk_pct=1.0),
        equity=EQUITY,
        config=CFG,
        settings=S(),
        equity_age_seconds=120.0,
        max_equity_age_seconds=30.0,
    )
    assert not stale.ok and stale.reject_reason == "stale_equity"
    unver = size_position(
        sig(account_risk_pct=1.0),
        equity=EQUITY,
        config=CFG,
        settings=S(),
        equity_verified=False,
    )
    assert not unver.ok and unver.reject_reason == "unverified_equity"


def test_migration_diff_never_silently_expands_risk() -> None:
    diff = migrate_risk_settings_diff(
        {"config_version": 1, "max_risk_pct": 1.0, "hard_max_risk_pct": 1.0},
        {"config_version": 2, "max_risk_pct": 2.0, "hard_max_risk_pct": 2.0},
    )
    assert diff["expands_risk"] is True
    assert diff["applied"] is False
    conflicts = detect_legacy_risk_conflict(
        {"mode": "live", "risk": {"reduce_to_fit": True, "config_version": 1}}
    )
    assert "reduce_to_fit_disallowed_in_live" in conflicts


# --- rehydration ------------------------------------------------------------------


def _mgr(tmp_path: Path, **risk: object) -> ExecutionManager:
    payload: dict[str, Any] = {
        "mode": "paper",
        "data_dir": str(tmp_path / "data"),
        "exchange": {"market_type": "usdt_swap"},
        "recovery": {"block_entries_until_reconciled": False},
        "risk": {
            "max_concurrent_positions": 10,
            "max_positions_per_symbol": 5,
            "max_portfolio_risk_pct": 50.0,
            **risk,
        },
        "entry": {"type": "limit", "max_slippage_pct": 1.0},
    }
    cfg = load_config(overrides=payload)
    conn = storage.connect(tmp_path / "audit.db")
    storage.init_schema(conn)

    class _Bal:
        def fetch_balance_quote(self, quote: str = "USDT") -> float:
            return 10_000.0

        def load_markets(self) -> dict:
            return {"BTC/USDT": {}}

        def supports_client_order_id(self) -> bool:
            return True

    mgr = ExecutionManager(cfg, _Bal(), conn)
    mgr.start()
    mgr.mark_reconciled()
    return mgr


def test_rehydrate_short_uses_adverse_stop_not_wrong_side(tmp_path: Path) -> None:
    mgr = _mgr(tmp_path)
    storage.upsert_position(
        mgr.conn,
        signal_id="sh1",
        symbol="BTC/USDT",
        side="short",
        qty=2.0,
        entry_price=100.0,
        status="open",
        has_stop=True,
    )
    storage.upsert_order(
        mgr.conn,
        client_order_id="sh1-sl",
        exchange_order_id="ex-sh1-sl",
        signal_id="sh1",
        leg="sl",
        symbol="BTC/USDT",
        side="buy",
        status="open",
        qty=2.0,
        filled=0.0,
        price=105.0,
    )
    assert mgr.rehydrate_risk_book() == 1
    pos = mgr.sizer.book.get("sh1")
    assert pos is not None
    # adverse = max(0, 105-100) * 2 = 10, plus modeled costs
    assert pos.initial_risk_usdt >= 10.0 - 1e-9
    assert pos.open_risk_usdt > 0.0


def test_rehydrate_confirmed_protected_long(tmp_path: Path) -> None:
    mgr = _mgr(tmp_path)
    storage.upsert_position(
        mgr.conn,
        signal_id="lg1",
        symbol="BTC/USDT",
        side="long",
        qty=2.0,
        entry_price=100.0,
        status="open",
        has_stop=True,
    )
    storage.upsert_order(
        mgr.conn,
        client_order_id="lg1-sl",
        exchange_order_id="ex-lg1-sl",
        signal_id="lg1",
        leg="sl",
        symbol="BTC/USDT",
        side="sell",
        status="open",
        qty=2.0,
        filled=0.0,
        price=95.0,
    )
    mgr.rehydrate_risk_book()
    pos = mgr.sizer.book.get("lg1")
    assert pos is not None
    assert pos.initial_risk_usdt >= 10.0 - 1e-9
    assert mgr.sizer.book.block_new_entries is False


def test_unconfirmed_breakeven_is_not_credited(tmp_path: Path) -> None:
    mgr = _mgr(tmp_path)
    storage.upsert_position(
        mgr.conn,
        signal_id="be1",
        symbol="BTC/USDT",
        side="long",
        qty=1.0,
        entry_price=100.0,
        status="open",
        has_stop=False,
    )
    storage.upsert_order(
        mgr.conn,
        client_order_id="be1-sl",
        exchange_order_id=None,
        signal_id="be1",
        leg="sl",
        symbol="BTC/USDT",
        side="sell",
        status="open",
        qty=1.0,
        filled=0.0,
        price=100.0,
    )
    mgr.rehydrate_risk_book()
    pos = mgr.sizer.book.get("be1")
    assert pos is not None
    assert pos.open_risk_usdt > 0.0
    assert mgr.sizer.book.block_new_entries is True


def test_missing_sl_blocks_new_entries_nonzero(tmp_path: Path) -> None:
    mgr = _mgr(tmp_path)
    storage.upsert_position(
        mgr.conn,
        signal_id="ns1",
        symbol="BTC/USDT",
        side="long",
        qty=1.0,
        entry_price=100.0,
        status="open",
        has_stop=False,
    )
    mgr.rehydrate_risk_book()
    pos = mgr.sizer.book.get("ns1")
    assert pos is not None
    assert pos.open_risk_usdt > 0.0
    assert mgr.sizer.book.block_new_entries is True
    opened = mgr.handle_signal_opened(sig(id="new-after-missing"))
    assert opened.get("ok") is False


def test_partial_fill_plus_residual_pending_adds_incremental_risk(tmp_path: Path) -> None:
    mgr = _mgr(tmp_path)
    storage.upsert_position(
        mgr.conn,
        signal_id="pf1",
        symbol="BTC/USDT",
        side="long",
        qty=1.0,
        entry_price=100.0,
        status="open",
        has_stop=True,
    )
    storage.upsert_order(
        mgr.conn,
        client_order_id="pf1-sl",
        exchange_order_id="ex-pf1-sl",
        signal_id="pf1",
        leg="sl",
        symbol="BTC/USDT",
        side="sell",
        status="open",
        qty=1.0,
        filled=0.0,
        price=95.0,
    )
    storage.upsert_order(
        mgr.conn,
        client_order_id="pf1-entry",
        exchange_order_id="ex-pf1-entry",
        signal_id="pf1",
        leg="entry",
        symbol="BTC/USDT",
        side="buy",
        status="partial",
        qty=2.0,
        filled=1.0,
        price=100.0,
    )
    mgr.rehydrate_risk_book()
    pos = mgr.sizer.book.get("pf1")
    assert pos is not None
    assert pos.remaining_qty == pytest.approx(2.0)
    # 2 units * 5 adverse = 10 plus costs
    assert pos.initial_risk_usdt >= 10.0 - 1e-9


def test_duplicate_order_callbacks_are_deduped(tmp_path: Path) -> None:
    mgr = _mgr(tmp_path)
    storage.upsert_position(
        mgr.conn,
        signal_id="dd1",
        symbol="BTC/USDT",
        side="long",
        qty=1.0,
        entry_price=100.0,
        status="open",
        has_stop=True,
    )
    for cid in ("dd1-sl-a", "dd1-sl-b"):
        storage.upsert_order(
            mgr.conn,
            client_order_id=cid,
            exchange_order_id="ex-same-sl",
            signal_id="dd1",
            leg="sl",
            symbol="BTC/USDT",
            side="sell",
            status="open",
            qty=1.0,
            filled=0.0,
            price=95.0,
        )
    n = mgr.rehydrate_risk_book()
    assert n == 1
    assert mgr.rehydrate_risk_book() == 0
    pos = mgr.sizer.book.get("dd1")
    assert pos is not None and pos.remaining_qty == pytest.approx(1.0)


def test_restart_rehydrate_is_consistent(tmp_path: Path) -> None:
    mgr = _mgr(tmp_path)
    storage.upsert_position(
        mgr.conn,
        signal_id="rs1",
        symbol="BTC/USDT",
        side="long",
        qty=1.0,
        entry_price=100.0,
        status="open",
        has_stop=True,
    )
    storage.upsert_order(
        mgr.conn,
        client_order_id="rs1-sl",
        exchange_order_id="ex-rs1",
        signal_id="rs1",
        leg="sl",
        symbol="BTC/USDT",
        side="sell",
        status="open",
        qty=1.0,
        filled=0.0,
        price=95.0,
    )
    mgr.rehydrate_risk_book()
    first = mgr.sizer.book.total_open_risk_usdt()
    mgr.sizer.book.close("rs1")
    mgr.rehydrate_risk_book()
    assert mgr.sizer.book.total_open_risk_usdt() == pytest.approx(first)


# --- reservation lifecycle --------------------------------------------------------


class _Paperish:
    venue = "paper"

    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []
        self.fail_create: BaseException | None = None
        self.last = 100.0

    def fetch_balance_quote(self, quote: str = "USDT") -> float:
        return 10_000.0

    def load_markets(self) -> dict:
        return {
            "BTC/USDT": {
                "limits": {"amount": {"min": 0.0001}, "cost": {"min": 1.0}},
                "precision": {"amount": 0.0001},
            }
        }

    def supports_client_order_id(self) -> bool:
        return True

    def fetch_ticker(self, symbol: str) -> dict[str, Any]:
        return {"last": self.last, "bid": self.last, "ask": self.last}

    def set_leverage_and_margin(self, *a: Any, **kw: Any) -> None:
        return None

    def create_order(self, *a: Any, **kw: Any) -> dict[str, Any]:
        if self.fail_create is not None:
            raise self.fail_create
        cid = kw.get("client_order_id") or "x"
        self.created.append({"cid": cid, "amount": a[3] if len(a) > 3 else kw.get("amount")})
        return {"id": f"ex-{cid}", "status": "open", "filled": 0.0, "price": 100.0}

    def cancel_order(self, *a: Any, **kw: Any) -> dict[str, Any]:
        return {}

    def fetch_order(self, *a: Any, **kw: Any) -> dict[str, Any] | None:
        return {"id": "ex", "status": "open", "filled": 0.0}

    def fetch_position(self, symbol: str) -> dict[str, Any] | None:
        return None

    def amount_to_precision(self, symbol: str, amount: float) -> float:
        return float(amount)

    def price_to_precision(self, symbol: str, price: float) -> float:
        return float(price)


def _live_mgr(tmp_path: Path, adapter: _Paperish) -> ExecutionManager:
    cfg = load_config(
        overrides={
            "mode": "paper",
            "data_dir": str(tmp_path / "data"),
            "exchange": {"market_type": "usdt_swap"},
            "recovery": {"block_entries_until_reconciled": False},
            "risk": {
                "max_concurrent_positions": 10,
                "max_positions_per_symbol": 5,
                "max_portfolio_risk_pct": 50.0,
            },
            "entry": {"type": "limit", "max_slippage_pct": 5.0},
            "signals": {"follow_api": True, "max_age_seconds": 3600},
        }
    )
    conn = storage.connect(tmp_path / "live.db")
    storage.init_schema(conn)
    mgr = ExecutionManager(cfg, adapter, conn)
    mgr.start()
    mgr.mark_reconciled()
    return mgr


def test_phantom_reservation_released_on_cancelled_unfilled_entry(tmp_path: Path) -> None:
    mgr = _mgr(tmp_path)
    r = mgr.sizer.plan_entry(sig(id="0f967d1d", account_risk_pct=0.5), equity=10_000.0)
    assert r.ok
    assert "0f967d1d" in mgr.sizer.book
    storage.upsert_order(
        mgr.conn,
        client_order_id="0f967d1d-entry",
        exchange_order_id="ex-0f967d1d",
        signal_id="0f967d1d",
        leg="entry",
        symbol="BTC/USDT",
        side="buy",
        status="open",
        qty=float(r.quantity or 1.0),
        filled=0.0,
        price=100.0,
    )
    out = mgr.handle_site_cancel_or_expire(sig(id="0f967d1d", status="cancelled"))
    assert out.get("ok") is True
    assert "0f967d1d" not in mgr.sizer.book


def test_concurrent_reservations_do_not_oversubscribe() -> None:
    book = OpenRiskBook()
    results: list[bool] = []

    def _try(sid: str) -> None:
        res = book.reserve(
            OpenPosition(
                signal_id=sid,
                strategy_id="1",
                initial_qty=1.0,
                remaining_qty=1.0,
                initial_risk_usdt=12.0,
                kind="pending",
            ),
            equity=1000.0,
            max_total_pct=2.0,
        )
        results.append(res.ok)

    threads = [threading.Thread(target=_try, args=(f"c{i}",)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(1 for ok in results if ok) == 1
    assert book.total_open_risk_usdt() == pytest.approx(12.0)


def test_timeout_unknown_submission_retains_reservation(tmp_path: Path) -> None:
    mgr = _mgr(tmp_path)
    r = mgr.sizer.plan_entry(sig(id="unk1", account_risk_pct=0.5), equity=10_000.0)
    assert r.ok
    mgr.sizer.book.mark_in_flight("unk1")
    storage.upsert_order(
        mgr.conn,
        client_order_id="unk1-entry",
        exchange_order_id=None,
        signal_id="unk1",
        leg="entry",
        symbol="BTC/USDT",
        side="buy",
        status="unknown",
        qty=1.0,
        filled=0.0,
        price=100.0,
    )
    released = mgr.prune_stale_risk_reservations()
    assert "unk1" not in released
    assert "unk1" in mgr.sizer.book
    storage.upsert_order(
        mgr.conn,
        client_order_id="unk1-entry",
        exchange_order_id=None,
        signal_id="unk1",
        leg="entry",
        symbol="BTC/USDT",
        side="buy",
        status="cancelled",
        qty=1.0,
        filled=0.0,
        price=100.0,
    )
    released = mgr.prune_stale_risk_reservations()
    assert "unk1" in released
    assert "unk1" not in mgr.sizer.book


def test_protective_exits_allowed_when_entries_blocked(tmp_path: Path) -> None:
    mgr = _mgr(tmp_path)
    storage.upsert_position(
        mgr.conn,
        signal_id="ex1",
        symbol="BTC/USDT",
        side="long",
        qty=1.0,
        entry_price=100.0,
        status="open",
        has_stop=False,
    )
    mgr.rehydrate_risk_book()
    assert mgr.sizer.book.block_new_entries is True
    blocked = mgr.handle_signal_opened(sig(id="blocked-new", account_risk_pct=0.5))
    assert blocked.get("ok") is False
    # Exits still operate: closing the book row is independent of the entry block.
    mgr.on_closed("ex1")
    assert "ex1" not in mgr.sizer.book


def test_decision_snapshots_are_persisted_and_immutable(tmp_path: Path) -> None:
    mgr = _mgr(tmp_path)
    storage.insert_decision_snapshot(
        mgr.conn,
        correlation_id="corr-1",
        signal_id="snap1",
        symbol="BTC/USDT",
        side="long",
        mode="paper",
        outcome="rejected",
        reason="max_portfolio_risk_pct",
        rejection_stage="portfolio_cap",
        policy_version=2,
        cap_source="max_portfolio_risk_pct",
        equity_usdt=1000.0,
        cap_pct=2.0,
        budget_usdt=20.0,
        open_risk_usdt=14.0,
        pending_risk_usdt=3.0,
        remaining_usdt=3.0,
        requested_risk_usdt=5.0,
        shortfall_usdt=2.0,
        qty_before_rounding=1.23,
        qty_after_rounding=1.2,
        state_freshness="ok",
        contributors_json='{"open":14,"pending":3}',
    )
    rows = storage.list_decision_snapshots(mgr.conn, signal_id="snap1")
    assert len(rows) == 1
    row = rows[0]
    assert row["shortfall_usdt"] == pytest.approx(2.0)
    assert row["requested_risk_usdt"] == pytest.approx(5.0)
    assert "secret" not in (row.get("contributors_json") or "").lower()
    storage.insert_decision_snapshot(
        mgr.conn,
        correlation_id="corr-2",
        signal_id="snap1",
        symbol="BTC/USDT",
        side="long",
        mode="paper",
        outcome="rejected",
        reason="api_key=SHOULD_NOT_PERSIST",
        contributors_json='{"api_key":"leak"}',
        created_at=row["created_at"],
    )
    rows2 = storage.list_decision_snapshots(mgr.conn, signal_id="snap1")
    assert len(rows2) == 2
    leaked = [r for r in rows2 if r["correlation_id"] == "corr-2"][0]
    assert leaked["contributors_json"] == "{}"
    # Original row unchanged.
    original = [r for r in rows2 if r["correlation_id"] == "corr-1"][0]
    assert original["shortfall_usdt"] == pytest.approx(2.0)


def test_already_reserved_does_not_double_count() -> None:
    book = OpenRiskBook()
    _seed(book, "a", 10.0)
    assert not book.would_exceed(new_risk_usdt=0.0, equity=1000.0, max_total_pct=2.0)
    assert book.would_exceed(new_risk_usdt=15.0, equity=1000.0, max_total_pct=2.0)
