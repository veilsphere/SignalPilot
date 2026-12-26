"""Regression tests for bugs found in the 2026-12-26 full codebase audit."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

from signalpilot.config import AppConfig, Mode
from signalpilot.exchange.kucoin import KuCoinAdapter
from signalpilot.exchange.markets_cache import MarketInfo
from signalpilot.exchange.paper import PaperBroker
from signalpilot.execution.manager import ExecutionManager
from signalpilot.execution.safety.pre_trade import check_pre_trade
from signalpilot.notify import templates as tpl
from signalpilot.risk.sizing import SizingResult
from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel
from signalpilot.storage import db as storage


def _make_signal(
    signal_id: str,
    *,
    symbol: str = "TAO/USDT",
    entry: float = 172.0,
    sl: float = 169.6,
    tp: float = 178.8,
    leverage: float | None = 2.0,
) -> NormalizedSignal:
    return NormalizedSignal(
        id=signal_id,
        symbol=symbol,
        side="long",
        entry=entry,
        sl=sl,
        initial_sl=sl,
        tps=[TakeProfitLevel(price=tp, portion=1.0, id="tp1")],
        status="open",
        channel="live",
        leverage=leverage,
        suggested_leverage=leverage,
        market_type="usdt_swap",
    )


def test_leverage_resolved_before_sizing_and_not_mutated_across_signals(tmp_path: Path) -> None:
    cfg = AppConfig(mode=Mode.paper, leverage=3)
    cfg.exchange.market_type = "usdt_swap"
    cfg.signals.follow_api = True
    cfg.sizing.risk_pct = 1.0
    cfg.entry.type = "limit"

    conn = storage.connect(tmp_path / "test.db")
    storage.init_schema(conn)
    broker = PaperBroker(starting_balance_usdt=204.9662798516)
    broker.connect()
    broker.seed_market("TAO/USDT", amount_step=0.01, min_cost=1.0)
    broker.set_ticker("TAO/USDT", last=172.0, bid=171.95, ask=172.05)
    broker.seed_market("ETH/USDT", amount_step=0.001, min_cost=1.0)
    broker.set_ticker("ETH/USDT", last=2000.0, bid=1999.5, ask=2000.5)
    mgr = ExecutionManager(cfg, broker, conn)
    mgr.start()

    # Signal 1 requests API leverage=2 while config.leverage=3.
    sig1 = _make_signal(
        "sig-lev-2", symbol="TAO/USDT", entry=172.0, sl=169.6, tp=178.8, leverage=2.0
    )
    res1 = mgr.handle_signal_opened(sig1)
    assert res1["ok"] is True
    sizing1: SizingResult = res1["sizing"]
    assert sizing1.leverage == 2
    assert sizing1.notional_usdt is not None and sizing1.margin_usdt is not None
    # Margin must be notional / 2, NOT notional / 3.
    assert abs(sizing1.margin_usdt - sizing1.notional_usdt / 2.0) < 1e-6
    # Shared sizer leverage must NOT be mutated by signal 1.
    assert mgr.sizer.leverage == 3

    # Signal 2 has no API leverage -> falls back to config.leverage=3 (not leaked 2).
    sig2 = _make_signal(
        "sig-lev-cfg", symbol="ETH/USDT", entry=2000.0, sl=1960.0, tp=2100.0, leverage=None
    )
    res2 = mgr.handle_signal_opened(sig2)
    assert res2["ok"] is True
    sizing2: SizingResult = res2["sizing"]
    assert sizing2.leverage == 3
    assert sizing2.notional_usdt is not None and sizing2.margin_usdt is not None
    assert abs(sizing2.margin_usdt - sizing2.notional_usdt / 3.0) < 1e-6
    conn.close()


def test_pre_trade_uses_resolved_sizing_leverage_not_config_leverage(tmp_path: Path) -> None:
    cfg = AppConfig(mode=Mode.paper, leverage=5)
    cfg.exchange.market_type = "usdt_swap"
    conn = storage.connect(tmp_path / "pt.db")
    storage.init_schema(conn)

    class _Adapter:
        def fetch_ticker(self, symbol: str) -> dict[str, Any]:
            return {"last": 100.0, "bid": 99.95, "ask": 100.05}

        def fetch_available_quote(self, quote: str = "USDT") -> float:
            # Enough for leverage=5 (200/5*1.05 = 42), NOT enough for leverage=2 (200/2*1.05 = 105).
            return 60.0

    sig = _make_signal("sig-pt", symbol="SOL/USDT", entry=100.0, sl=98.0, tp=106.0, leverage=2.0)
    sizing = SizingResult(
        ok=True,
        quantity=2.0,
        entry=100.0,
        stop=98.0,
        notional_usdt=200.0,
        margin_usdt=100.0,
        leverage=2,
        risk_usdt=4.0,
    )
    reason = check_pre_trade(
        sig,
        sizing=sizing,
        config=cfg,
        adapter=_Adapter(),
        conn=conn,
        symbol="SOL/USDT",
        equity=200.0,
    )
    assert reason == "insufficient_margin"
    conn.close()


def test_snap_amount_rescales_notional_margin_risk_and_book(tmp_path: Path) -> None:
    cfg = AppConfig(mode=Mode.paper, leverage=2)
    cfg.exchange.market_type = "usdt_swap"
    cfg.signals.follow_api = True
    cfg.sizing.risk_pct = 1.0
    cfg.entry.type = "limit"

    conn = storage.connect(tmp_path / "snap.db")
    storage.init_schema(conn)
    broker = PaperBroker(starting_balance_usdt=200.0)
    broker.connect()
    broker.seed_market("TAO/USDT", amount_step=0.01, min_cost=1.0)
    broker.set_ticker("TAO/USDT", last=172.0, bid=171.95, ask=172.05)
    mgr = ExecutionManager(cfg, broker, conn)
    mgr.start()

    # Provide a coarse amount_increment=0.5 so snap_amount_for_market reduces qty from ~0.70 to 0.5.
    info = MarketInfo(
        symbol="TAO/USDT",
        base="TAO",
        quote="USDT",
        price_increment=Decimal("0.01"),
        amount_increment=Decimal("0.5"),
        min_amount=0.5,
    )
    mgr._market_info = lambda _sym, **_kw: info  # type: ignore[method-assign]

    sig = _make_signal("sig-snap", symbol="TAO/USDT", entry=172.0, sl=169.6, tp=178.8, leverage=2.0)
    res = mgr.handle_signal_opened(sig)
    assert res["ok"] is True
    sizing: SizingResult = res["sizing"]
    assert sizing.quantity == 0.5
    assert sizing.notional_usdt is not None and abs(sizing.notional_usdt - 86.0) < 1e-6
    assert sizing.margin_usdt is not None and abs(sizing.margin_usdt - 43.0) < 1e-6
    book_pos = mgr.sizer.book.get("sig-snap")
    assert book_pos is not None
    assert book_pos.initial_qty == 0.5
    assert (
        sizing.risk_usdt is not None and abs(book_pos.initial_risk_usdt - sizing.risk_usdt) < 1e-6
    )
    conn.close()


def test_circuit_breaker_templates_render_without_type_error() -> None:
    for lang in ("en", "fa"):
        tripped = tpl.render_circuit_breaker_tripped(failures=3, window_s=300, lang=lang)
        assert isinstance(tripped, str) and len(tripped) > 0
        reset = tpl.render_circuit_breaker_reset(lang=lang)
        assert isinstance(reset, str) and len(reset) > 0


def test_kucoin_base_to_lots_payload_handles_fractional_lot_size() -> None:
    ad = KuCoinAdapter(
        api_key=None,
        api_secret=None,
        passphrase=None,
        market_type="usdt_swap",
    )
    ad._contract_meta["TEST/USDT"] = {"multiplier": 1.0, "lotSize": 0.1}
    ad._size_payload = lambda _sym, amt: str(amt)  # type: ignore[method-assign]
    ad._futures_multiplier = lambda _sym: 1.0  # type: ignore[method-assign]
    out = ad._base_to_lots_payload("TEST/USDT", 1.25)
    assert out == "1.2"
