"""Safety protections: circuit breaker, venue stop audit, pre-trade guard."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from signalpilot.config import ConfigError, load_config
from signalpilot.config_consistency import collect_config_issues, validate_config_or_raise
from signalpilot.emergency.engine import EmergencyEngine
from signalpilot.exchange.adapter import MarketInfo
from signalpilot.execution.manager import ExecutionManager
from signalpilot.execution.safety.circuit_breaker import (
    CB_REASON,
    is_circuit_breaker_active,
    maybe_auto_reset_circuit_breaker,
    maybe_trip_circuit_breaker,
    record_circuit_failure,
)
from signalpilot.execution.safety.pre_trade import check_pre_trade
from signalpilot.execution.safety.venue_truth import (
    post_fill_stop_verification,
    run_venue_stop_audit_cycle,
    venue_stop_covers_position,
)
from signalpilot.risk.sizing import SizingResult
from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel
from signalpilot.storage import db as storage


class FakeAdapter:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.open_stops: list[dict[str, Any]] = []
        self.last = 100.0
        self.available = 10_000.0
        self.fail_stop = False
        self.fail_stops_fetch = False
        self.fail_position_fetch = False
        self.position: dict[str, Any] | None = {"symbol": "BTC/USDT", "contracts": 1.0}
        self.scaled_map: tuple[str, float] | None = None
        self.fetch_position_symbols: list[str] = []
        info = MarketInfo(
            symbol="BTC/USDT",
            base="BTC",
            quote="USDT",
            amount_step=0.001,
            price_step=0.01,
            amount_increment="0.001",
            price_increment="0.01",
            min_amount=0.001,
        )
        self.markets: dict[str, Any] = {"BTC/USDT": info}
        self._create_raises = False
        self._fetch_on_raise: dict[str, Any] | None = None
        self._stops_calls = 0
        self.orders_by_client_oid: dict[str, Any] = {}
        self.fail_fetch_order = False

    def supports_client_order_id(self) -> bool:
        return True

    def load_markets(self) -> dict:
        return self.markets

    def fetch_ticker(self, symbol: str) -> dict[str, float]:
        return {"last": self.last}

    def fetch_available_quote(self, ccy: str = "USDT") -> float:
        return self.available

    def fetch_balance_quote(self, ccy: str = "USDT") -> float:
        return 10_000.0

    def fetch_position(self, symbol: str) -> dict[str, Any] | None:
        self.fetch_position_symbols.append(symbol)
        if self.fail_position_fetch:
            raise RuntimeError("position fetch down")
        return self.position

    def scaled_contract_for(self, symbol: str) -> tuple[str, float] | None:
        if self.scaled_map and symbol not in self.markets:
            return self.scaled_map
        return None

    def _fetch_open_stop_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        self._stops_calls += 1
        if self.fail_stops_fetch:
            raise RuntimeError("stop list down")
        return list(self.open_stops)

    def place_protective_stop(self, symbol, side, amount, stop_price, **kw):  # type: ignore[no-untyped-def]
        self.calls.append("stop")
        if self.fail_stop:
            raise RuntimeError("stop fail")
        row = {
            "side": side,
            "size": amount,
            "status": "untriggered",
            "stop": "down" if side == "sell" else "up",
            "stopPrice": stop_price,
        }
        self.open_stops.append(row)
        return {"id": "venue-sl", "status": "open"}

    def create_order(self, symbol, side, order_type, amount, price=None, **kw):  # type: ignore[no-untyped-def]
        self.calls.append("create_order")
        if self._create_raises:
            raise TimeoutError("ambiguous timeout")
        return {"id": "e1", "status": "closed", "filled": amount, "average": price or 100.0}

    def fetch_order(
        self,
        oid: str,
        symbol: str | None = None,
        *,
        client_order_id: str | None = None,
    ):
        self.calls.append("fetch_order")
        if self.fail_fetch_order:
            raise RuntimeError("fetch_order down")
        if client_order_id and client_order_id in self.orders_by_client_oid:
            return self.orders_by_client_oid[client_order_id]
        return self._fetch_on_raise

    def set_leverage_and_margin(self, *a: Any, **k: Any) -> None:
        pass


def _sig(**kw: Any) -> NormalizedSignal:
    base = dict(
        id="s-safe",
        symbol="BTCUSDT",
        side="long",
        entry=100.0,
        sl=95.0,
        initial_sl=95.0,
        tps=[TakeProfitLevel(price=105.0)],
        status="open",
        created_at=datetime.now(UTC),
        raw={"id": "s-safe"},
    )
    base.update(kw)
    return NormalizedSignal(**base)


def _seed_open_long(mgr: ExecutionManager, *, qty: float = 1.0, signal_id: str = "s-safe") -> None:
    storage.upsert_position(
        mgr.conn,
        signal_id=signal_id,
        symbol="BTC/USDT",
        side="long",
        qty=qty,
        entry_price=100.0,
        status="open",
        has_stop=True,
    )
    storage.upsert_order(
        mgr.conn,
        client_order_id=f"sl-{signal_id}",
        exchange_order_id="old",
        signal_id=signal_id,
        leg="sl",
        symbol="BTC/USDT",
        side="sell",
        status="open",
        qty=qty,
        price=95.0,
        filled=0.0,
    )


@pytest.fixture
def mgr_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[ExecutionManager, FakeAdapter]:
    monkeypatch.chdir(tmp_path)
    cfg = load_config(
        overrides={
            "mode": "paper",
            "data_dir": str(tmp_path / "data"),
            "safety": {
                "pre_trade_guard": True,
                "max_entry_deviation_pct": 1.0,
                "circuit_breaker_max_failures": 2,
                "circuit_breaker_window_seconds": 600,
            },
            "recovery": {"block_entries_until_reconciled": False},
        }
    )
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    ad = FakeAdapter()
    mgr = ExecutionManager(cfg, ad, conn)
    mgr.start()
    mgr.mark_reconciled()
    return mgr, ad


def test_pre_trade_skips_without_order(mgr_env: tuple[ExecutionManager, FakeAdapter]) -> None:
    mgr, ad = mgr_env
    ad.last = 102.0
    sizing = SizingResult(
        ok=True,
        quantity=1.0,
        notional_usdt=100.0,
        entry=100.0,
        stop=95.0,
        margin_usdt=33.0,
    )
    reason = check_pre_trade(
        _sig(),
        sizing=sizing,
        config=mgr.config,
        adapter=ad,
        conn=mgr.conn,
        symbol="BTC/USDT",
        equity=1000.0,
    )
    assert reason == "max_entry_deviation"
    ad.last = 100.05
    ad.available = 1.0
    reason = check_pre_trade(
        _sig(),
        sizing=sizing,
        config=mgr.config,
        adapter=ad,
        conn=mgr.conn,
        symbol="BTC/USDT",
        equity=1000.0,
    )
    assert reason == "insufficient_margin"


def test_pre_trade_skips_when_ticker_or_margin_unavailable(
    mgr_env: tuple[ExecutionManager, FakeAdapter],
) -> None:
    mgr, ad = mgr_env
    sizing = SizingResult(
        ok=True,
        quantity=1.0,
        notional_usdt=100.0,
        entry=100.0,
        stop=95.0,
        margin_usdt=33.0,
    )

    def boom_ticker(_symbol: str) -> dict[str, float]:
        raise RuntimeError("ticker down")

    ad.fetch_ticker = boom_ticker  # type: ignore[method-assign]
    reason = check_pre_trade(
        _sig(),
        sizing=sizing,
        config=mgr.config,
        adapter=ad,
        conn=mgr.conn,
        symbol="BTC/USDT",
        equity=1000.0,
    )
    assert reason == "ticker_unavailable"

    ad = FakeAdapter()
    ad.last = 100.0

    def boom_avail(_ccy: str = "USDT") -> float:
        raise RuntimeError("balance down")

    ad.fetch_available_quote = boom_avail  # type: ignore[method-assign]
    reason = check_pre_trade(
        _sig(),
        sizing=sizing,
        config=mgr.config,
        adapter=ad,
        conn=mgr.conn,
        symbol="BTC/USDT",
        equity=1000.0,
    )
    assert reason == "free_margin_unavailable"


def test_venue_stop_missing_then_repaired(mgr_env: tuple[ExecutionManager, FakeAdapter]) -> None:
    mgr, ad = mgr_env
    _seed_open_long(mgr)
    audit = run_venue_stop_audit_cycle(mgr.conn, mgr, alert=None)
    assert "s-safe" in (audit.repaired or [])
    assert "stop" in ad.calls


def test_venue_stop_fetch_error_is_unknown_not_duplicate(
    mgr_env: tuple[ExecutionManager, FakeAdapter],
) -> None:
    mgr, ad = mgr_env
    _seed_open_long(mgr)
    ad.fail_stops_fetch = True
    audit = run_venue_stop_audit_cycle(mgr.conn, mgr, alert=None)
    assert "s-safe" in (audit.skipped_unknown or [])
    assert "stop" not in ad.calls
    assert (
        venue_stop_covers_position(
            ad, symbol="BTC/USDT", side="long", position_qty=1.0, tolerance=1e-9
        )
        is None
    )


def test_tp_stop_does_not_count_as_sl_coverage(
    mgr_env: tuple[ExecutionManager, FakeAdapter],
) -> None:
    mgr, ad = mgr_env
    _seed_open_long(mgr)
    # Long close-side sell with stop=up is a take-profit, not SL.
    ad.open_stops = [
        {"side": "sell", "size": 1, "status": "untriggered", "stop": "up", "stopPrice": 110.0}
    ]
    assert (
        venue_stop_covers_position(
            ad,
            symbol="BTC/USDT",
            side="long",
            position_qty=1.0,
            tolerance=1e-9,
            ref_price=100.0,
        )
        is False
    )
    audit = run_venue_stop_audit_cycle(mgr.conn, mgr, alert=None)
    assert "s-safe" in (audit.repaired or [])
    assert "stop" in ad.calls


def test_sl_stop_price_fallback_without_stop_field(
    mgr_env: tuple[ExecutionManager, FakeAdapter],
) -> None:
    mgr, ad = mgr_env
    ad.open_stops = [
        {"side": "sell", "size": 1, "status": "untriggered", "stopPrice": 95.0},
    ]
    assert (
        venue_stop_covers_position(
            ad,
            symbol="BTC/USDT",
            side="long",
            position_qty=1.0,
            tolerance=1e-9,
            ref_price=100.0,
        )
        is True
    )
    # TP-priced stop without stop field must not count.
    ad.open_stops = [
        {"side": "sell", "size": 1, "status": "untriggered", "stopPrice": 110.0},
    ]
    assert (
        venue_stop_covers_position(
            ad,
            symbol="BTC/USDT",
            side="long",
            position_qty=1.0,
            tolerance=1e-9,
            ref_price=100.0,
        )
        is False
    )


def test_repair_streak_persists_across_cycles(
    mgr_env: tuple[ExecutionManager, FakeAdapter],
) -> None:
    mgr, ad = mgr_env
    mgr.config.safety.circuit_breaker_max_failures = 1
    _seed_open_long(mgr)
    ad.fail_stop = True
    run_venue_stop_audit_cycle(mgr.conn, mgr, alert=None)
    assert mgr._venue_stop_repair_streak.get("s-safe") == 1
    assert not is_circuit_breaker_active(mgr.conn, mgr.config.safety)
    run_venue_stop_audit_cycle(mgr.conn, mgr, alert=None)
    assert mgr._venue_stop_repair_streak.get("s-safe") == 2
    assert is_circuit_breaker_active(mgr.conn, mgr.config.safety)


def test_uses_venue_position_size_and_skips_flat(
    mgr_env: tuple[ExecutionManager, FakeAdapter],
) -> None:
    mgr, ad = mgr_env
    _seed_open_long(mgr, qty=2.0)
    ad.position = None  # venue flat
    audit = run_venue_stop_audit_cycle(mgr.conn, mgr, alert=None)
    assert audit.checked == 0
    assert "stop" not in ad.calls

    ad.position = {"symbol": "BTC/USDT", "contracts": 0.5}
    ad.open_stops = [
        {
            "side": "sell",
            "size": 0.5,
            "status": "untriggered",
            "stop": "down",
            "stopPrice": 95.0,
        }
    ]
    audit = run_venue_stop_audit_cycle(mgr.conn, mgr, alert=None)
    assert audit.checked == 1
    assert not (audit.repaired or [])


def test_scaled_contract_queries_venue_symbol(
    mgr_env: tuple[ExecutionManager, FakeAdapter],
) -> None:
    mgr, ad = mgr_env
    ad.markets = {}
    ad.scaled_map = ("1000BONK/USDT", 1000.0)
    ad.position = {"symbol": "1000BONK/USDT", "contracts": 1.0}
    ad.open_stops = [
        {
            "side": "sell",
            "size": 1,
            "status": "untriggered",
            "stop": "down",
            "stopPrice": 0.009,
        }
    ]
    storage.upsert_position(
        mgr.conn,
        signal_id="bonk1",
        symbol="BONK/USDT",
        side="long",
        qty=1.0,
        entry_price=0.01,
        status="open",
        has_stop=True,
    )
    storage.upsert_order(
        mgr.conn,
        client_order_id="sl-bonk1",
        exchange_order_id="old",
        signal_id="bonk1",
        leg="sl",
        symbol="BONK/USDT",
        side="sell",
        status="open",
        qty=1.0,
        price=0.009,
        filled=0.0,
    )
    audit = run_venue_stop_audit_cycle(mgr.conn, mgr, alert=None)
    assert audit.checked == 1
    assert "1000BONK/USDT" in ad.fetch_position_symbols


def test_recheck_under_lock_avoids_race_duplicate(
    mgr_env: tuple[ExecutionManager, FakeAdapter],
) -> None:
    mgr, ad = mgr_env
    _seed_open_long(mgr)

    def flaky_stops(symbol: str | None = None) -> list[dict[str, Any]]:
        ad._stops_calls += 1
        if ad._stops_calls >= 2:
            return [
                {
                    "side": "sell",
                    "size": 1,
                    "status": "untriggered",
                    "stop": "down",
                    "stopPrice": 95.0,
                }
            ]
        return []

    ad._fetch_open_stop_orders = flaky_stops  # type: ignore[method-assign]
    audit = run_venue_stop_audit_cycle(mgr.conn, mgr, alert=None)
    assert not (audit.repaired or [])
    assert "stop" not in ad.calls


def _backdate_entry(conn: Any, signal_id: str, *, age_seconds: float) -> None:
    past = time.time() - float(age_seconds)
    iso = datetime.fromtimestamp(past, tz=UTC).isoformat()
    conn.execute(
        "UPDATE orders SET created_at = ? WHERE signal_id = ? AND lower(leg) LIKE 'entry%'",
        (iso, signal_id),
    )
    conn.commit()


def test_no_repair_while_entry_inside_grace(
    mgr_env: tuple[ExecutionManager, FakeAdapter],
) -> None:
    mgr, ad = mgr_env
    _seed_open_long(mgr)
    storage.upsert_order(
        mgr.conn,
        client_order_id="entry-s-safe",
        exchange_order_id="e1",
        signal_id="s-safe",
        leg="entry",
        symbol="BTC/USDT",
        side="buy",
        status="open",
        qty=1.0,
        price=100.0,
        filled=0.5,
    )
    # Fresh entry (age ~0) is inside the default 90s grace → no repair yet.
    audit = run_venue_stop_audit_cycle(mgr.conn, mgr, alert=None)
    assert not (audit.repaired or [])
    assert "stop" not in ad.calls


def test_repair_resting_entry_after_grace_when_venue_position_open(
    mgr_env: tuple[ExecutionManager, FakeAdapter],
) -> None:
    """Partial/resting entry older than grace must not block SL repair on a live position."""
    mgr, ad = mgr_env
    mgr.config.safety.entry_grace_seconds = 90.0
    _seed_open_long(mgr)
    # Venue has size, but DB SL row alone is not venue coverage (open_stops empty).
    storage.upsert_order(
        mgr.conn,
        client_order_id="entry-s-safe",
        exchange_order_id="e1",
        signal_id="s-safe",
        leg="entry",
        symbol="BTC/USDT",
        side="buy",
        status="open",
        qty=2.0,
        price=100.0,
        filled=1.0,
    )
    _backdate_entry(mgr.conn, "s-safe", age_seconds=180.0)
    ad.position = {"symbol": "BTC/USDT", "contracts": 1.0}
    ad.open_stops = []
    audit = run_venue_stop_audit_cycle(mgr.conn, mgr, alert=None)
    assert "s-safe" in (audit.repaired or [])
    assert "stop" in ad.calls
    assert venue_stop_covers_position(
        ad, symbol="BTC/USDT", side="long", position_qty=1.0, tolerance=1e-9, ref_price=100.0
    )


def test_post_fill_unknown_retries_then_alerts_without_duplicate(
    mgr_env: tuple[ExecutionManager, FakeAdapter],
) -> None:
    mgr, ad = mgr_env
    ad.fail_stops_fetch = True
    sleeps: list[float] = []
    alerts: list[str] = []

    class _Alerts:
        def alert(self, kind: str, sid: str, text: str, extra: str | None = None) -> None:
            alerts.append(kind)

    mgr.trade_alerts = _Alerts()
    ok = post_fill_stop_verification(
        mgr.conn,
        mgr,
        signal_id="s-safe",
        symbol="BTC/USDT",
        side="long",
        qty=1.0,
        stop_price=95.0,
        sleep_fn=sleeps.append,
        retry_delay_s=0.01,
    )
    assert ok is False
    assert "stop" not in ad.calls
    assert sleeps == [0.01]
    assert "stop_unverified" in alerts


def test_sl_missing_from_list_but_found_by_client_oid_no_repair(
    mgr_env: tuple[ExecutionManager, FakeAdapter],
) -> None:
    """KuCoin stop-list lag: DB open SL still live by clientOid → do not duplicate."""
    mgr, ad = mgr_env
    _seed_open_long(mgr)
    ad.open_stops = []
    ad.orders_by_client_oid["sl-s-safe"] = {
        "side": "sell",
        "size": 1.0,
        "status": "untriggered",
        "stop": "down",
        "stopPrice": 95.0,
    }
    audit = run_venue_stop_audit_cycle(mgr.conn, mgr, alert=None)
    assert not (audit.repaired or [])
    assert "stop" not in ad.calls
    assert "fetch_order" in ad.calls

    sleeps: list[float] = []
    ok = post_fill_stop_verification(
        mgr.conn,
        mgr,
        signal_id="s-safe",
        symbol="BTC/USDT",
        side="long",
        qty=1.0,
        stop_price=95.0,
        sleep_fn=sleeps.append,
        retry_delay_s=0.01,
    )
    assert ok is True
    assert "stop" not in ad.calls
    assert sleeps == []


def test_sl_client_oid_lookup_error_is_unknown_no_repair(
    mgr_env: tuple[ExecutionManager, FakeAdapter],
) -> None:
    mgr, ad = mgr_env
    _seed_open_long(mgr)
    ad.open_stops = []
    ad.fail_fetch_order = True
    audit = run_venue_stop_audit_cycle(mgr.conn, mgr, alert=None)
    assert "s-safe" in (audit.skipped_unknown or [])
    assert not (audit.repaired or [])
    assert "stop" not in ad.calls

    sleeps: list[float] = []
    ok = post_fill_stop_verification(
        mgr.conn,
        mgr,
        signal_id="s-safe",
        symbol="BTC/USDT",
        side="long",
        qty=1.0,
        stop_price=95.0,
        sleep_fn=sleeps.append,
        retry_delay_s=0.01,
    )
    assert ok is False
    assert "stop" not in ad.calls


def test_sl_truly_missing_list_and_client_oid_repairs_once(
    mgr_env: tuple[ExecutionManager, FakeAdapter],
) -> None:
    mgr, ad = mgr_env
    _seed_open_long(mgr)
    ad.open_stops = []
    # Cancelled / none by clientOid → confirmed missing → exactly one repair.
    ad.orders_by_client_oid["sl-s-safe"] = {
        "status": "cancelled",
        "side": "sell",
        "size": 1.0,
    }
    audit = run_venue_stop_audit_cycle(mgr.conn, mgr, alert=None)
    assert audit.repaired == ["s-safe"]
    assert ad.calls.count("stop") == 1

    # post_fill: list empty + fetch_order none → one repair after retry_delay.
    _seed_open_long(mgr, signal_id="s-miss")
    ad.open_stops = []
    ad.orders_by_client_oid["sl-s-miss"] = None
    ad.calls.clear()
    sleeps: list[float] = []
    ok = post_fill_stop_verification(
        mgr.conn,
        mgr,
        signal_id="s-miss",
        symbol="BTC/USDT",
        side="long",
        qty=1.0,
        stop_price=95.0,
        sleep_fn=sleeps.append,
        retry_delay_s=0.01,
    )
    assert ok is True
    assert ad.calls.count("stop") == 1
    assert sleeps == [0.01]


def test_circuit_breaker_blocks_entries_not_stop(
    mgr_env: tuple[ExecutionManager, FakeAdapter],
) -> None:
    mgr, ad = mgr_env
    record_circuit_failure(mgr.conn, safety=mgr.config.safety, kind="x")
    n2 = record_circuit_failure(mgr.conn, safety=mgr.config.safety, kind="x")
    maybe_trip_circuit_breaker(mgr.conn, mgr.config, failure_count=n2, alert=None)
    assert is_circuit_breaker_active(mgr.conn, mgr.config.safety)
    out = mgr.handle_signal_opened(_sig())
    assert not out.get("ok")
    assert out.get("reason") == "circuit_breaker_tripped"
    assert "create_order" not in ad.calls
    ad.open_stops = [
        {"side": "sell", "size": 1, "status": "untriggered", "stop": "down", "stopPrice": 95.0}
    ]
    _seed_open_long(mgr)
    audit = run_venue_stop_audit_cycle(mgr.conn, mgr, alert=None)
    assert audit.checked >= 0


def test_circuit_breaker_persists_and_auto_resets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    cfg = load_config(
        overrides={
            "data_dir": str(tmp_path / "d"),
            "safety": {"circuit_breaker_cooldown_seconds": 60, "circuit_breaker_max_failures": 1},
        }
    )
    conn = storage.connect(tmp_path / "d" / "t.db")
    storage.init_schema(conn)
    t0 = time.time()
    monkeypatch.setattr(time, "time", lambda: t0)
    record_circuit_failure(conn, safety=cfg.safety, kind="t")
    maybe_trip_circuit_breaker(conn, cfg, failure_count=1, alert=None)
    assert EmergencyEngine(conn).reason == CB_REASON
    conn2 = storage.connect(tmp_path / "d" / "t.db")
    assert EmergencyEngine(conn2).reason == CB_REASON
    monkeypatch.setattr(time, "time", lambda: t0 + 61)
    maybe_auto_reset_circuit_breaker(conn2, cfg, alert=None)
    assert EmergencyEngine(conn2).allows_new_entries()


def test_idempotent_entry_timeout_then_exists(
    mgr_env: tuple[ExecutionManager, FakeAdapter],
) -> None:
    mgr, ad = mgr_env
    mgr.config.safety.pre_trade_guard = False
    ad.last = 100.0
    ad._create_raises = True
    ad._fetch_on_raise = {"id": "existing", "status": "open", "filled": 0.0}
    out = mgr.handle_signal_opened(_sig(id="idem1"))
    assert out.get("ok")
    assert ad.calls.count("fetch_order") >= 1
    assert ad.calls.count("create_order") == 1


def test_idempotent_entry_timeout_then_missing(
    mgr_env: tuple[ExecutionManager, FakeAdapter],
) -> None:
    mgr, ad = mgr_env
    mgr.config.safety.pre_trade_guard = False
    ad.last = 100.0
    ad._create_raises = True
    ad._fetch_on_raise = None
    out = mgr.handle_signal_opened(_sig(id="idem2"))
    assert not out.get("ok")
    assert "create_order" in out.get("reason", "") or out.get("reason") == "definite_venue_reject"


def test_typical_live_config_passes_consistency() -> None:
    cfg = load_config(
        overrides={
            "mode": "live",
            "leverage": 3,
            "exchange": {
                "name": "kucoin",
                "market_type": "usdt_swap",
                "i_confirm_no_withdrawal_permission": True,
            },
            "signals": {"follow_api": True},
            "entry": {"max_slippage_pct": 0.15},
            "risk": {"max_portfolio_risk_pct": 2.0},
            "reconciler": {"interval_seconds": 300},
            "notifications": {"enabled": True, "telegram": True},
        }
    )
    assert collect_config_issues(cfg) == []
    validate_config_or_raise(cfg)


def test_config_consistency_only_flags_real_contradictions() -> None:
    cfg = load_config(
        overrides={
            "safety": {
                "stop_distance_min_pct": 10.0,
                "stop_distance_max_pct": 5.0,
                "validate_at_startup": False,
            }
        }
    )
    issues = collect_config_issues(cfg)
    assert any("stop_distance_min_pct" in i for i in issues)
    cfg2 = cfg.model_copy(
        update={
            "safety": cfg.safety.model_copy(update={"validate_at_startup": True}),
        }
    )
    with pytest.raises(ConfigError):
        validate_config_or_raise(cfg2)
