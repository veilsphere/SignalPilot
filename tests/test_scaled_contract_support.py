"""KuCoin 1000× scaled-contract translation at the signal boundary."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from signalpilot.config import load_config
from signalpilot.exchange.kucoin import KUCOIN_FUTURES_URL
from signalpilot.execution.manager import ExecutionManager
from signalpilot.execution.scaled_symbol import scale_signal, venue_signal
from signalpilot.signals.models import EntryZone, NormalizedSignal, TakeProfitLevel
from signalpilot.storage import db as storage
from tests.test_kucoin_orders import _futures_adapter, _mock_futures_guards, _prime_market


def _bonk_signal(*, sid: str = "bonk1", sl: float | None = None) -> NormalizedSignal:
    return NormalizedSignal(
        id=sid,
        symbol="BONK/USDT",
        side="short",
        entry=2.154e-6,
        sl=sl if sl is not None else 2.3057e-6,
        initial_sl=2.3057e-6,
        account_risk_pct=1.0,
        risk_pct=7.04,
        tps=[
            TakeProfitLevel(price=2.12e-6),
            TakeProfitLevel(price=2.08e-6),
            TakeProfitLevel(price=2.0e-6),
        ],
        status="open",
        raw={"id": sid},
    )


def _prime_bonk_market(ad) -> None:
    _prime_market(ad, "1000BONK/USDT", futures=True, multiplier=1000.0, lot_size=1.0)
    info = ad._markets["1000BONK/USDT"]
    ad._markets["1000BONK/USDT"] = replace(
        info, price_step=1e-6, price_increment="0.000001", amount_step=1000.0, min_amount=1000.0
    )
    ad._contract_meta["1000BONK/USDT"]["tickSize"] = 1e-6
    ad._contract_meta["1000BONK/USDT"]["multiplier"] = 1000.0
    ad._contract_meta["1000BONK/USDT"]["venue_symbol"] = "1000BONKUSDTM"


def test_scale_signal_scales_prices_not_risk() -> None:
    sig = _bonk_signal(sid="u1")
    sig = sig.model_copy(
        update={
            "entry_zone": EntryZone(low=2.1e-6, high=2.2e-6),
            "entries": [2.15e-6, 2.16e-6],
            "close_price": 2.05e-6,
            "score": 42.0,
            "leverage": 5.0,
        }
    )
    out = scale_signal(sig, venue_symbol="1000BONK/USDT", factor=1000.0)
    assert out.symbol == "1000BONK/USDT"
    assert out.entry == pytest.approx(2.154e-3)
    assert out.sl == pytest.approx(2.3057e-3)
    assert out.initial_sl == pytest.approx(2.3057e-3)
    assert out.tps[0].price == pytest.approx(2.12e-3)
    assert out.entry_zone is not None
    assert out.entry_zone.low == pytest.approx(2.1e-3)
    assert out.entries == pytest.approx([2.15e-3, 2.16e-3])
    assert out.close_price == pytest.approx(2.05e-3)
    assert out.account_risk_pct == 1.0
    assert out.risk_pct == 7.04
    assert out.score == 42.0
    assert out.leverage == 5.0
    assert sig.entry == pytest.approx(2.154e-6)
    assert out.tps[0].portion is None


@respx.mock
def test_scaled_contract_for_maps_bonk() -> None:
    ad = _futures_adapter()
    _prime_bonk_market(ad)
    assert ad.scaled_contract_for("BONK/USDT") == ("1000BONK/USDT", 1000.0)


@respx.mock
def test_bonk_entry_uses_scaled_symbol_and_prices(tmp_path: Path) -> None:
    _mock_futures_guards()
    posted: list[dict[str, Any]] = []

    def capture(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/orders") and request.method == "POST":
            posted.append(json.loads(request.content.decode()))
        return httpx.Response(200, json={"code": "200000", "data": {"orderId": "o1"}})

    respx.post(f"{KUCOIN_FUTURES_URL}/api/v1/orders").mock(side_effect=capture)
    respx.get(f"{KUCOIN_FUTURES_URL}/api/v1/orders/byClientOid").mock(
        return_value=httpx.Response(200, json={"code": "200000", "data": None})
    )
    respx.get(f"{KUCOIN_FUTURES_URL}/api/v1/orders/o1").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": "200000",
                "data": {
                    "id": "o1",
                    "orderId": "o1",
                    "symbol": "1000BONKUSDTM",
                    "isActive": False,
                    "cancelExist": False,
                    "size": "1",
                    "dealSize": "1",
                    "dealValue": "2.154",
                    "price": "0.002154",
                    "avgDealPrice": "0.002154",
                },
            },
        )
    )
    respx.get(f"{KUCOIN_FUTURES_URL}/api/v1/ticker").mock(
        return_value=httpx.Response(
            200, json={"code": "200000", "data": {"price": "0.002154", "symbol": "1000BONKUSDTM"}}
        )
    )
    respx.get(f"{KUCOIN_FUTURES_URL}/api/v1/account-overview").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": "200000",
                "data": {"accountEquity": "100000", "availableBalance": "100000"},
            },
        )
    )
    respx.get(f"{KUCOIN_FUTURES_URL}/api/v2/position/getMarginMode").mock(
        return_value=httpx.Response(200, json={"code": "200000", "data": {"marginMode": "CROSS"}})
    )
    respx.post(f"{KUCOIN_FUTURES_URL}/api/v2/position/changeMarginMode").mock(
        return_value=httpx.Response(200, json={"code": "200000", "data": {}})
    )
    respx.post(f"{KUCOIN_FUTURES_URL}/api/v2/changeCrossUserLeverage").mock(
        return_value=httpx.Response(200, json={"code": "200000", "data": {}})
    )

    conn = storage.connect(tmp_path / "s.db")
    storage.init_schema(conn)
    ad = _futures_adapter()
    _prime_bonk_market(ad)
    _prime_market(ad, "DOGE/USDT", futures=True, multiplier=1.0, lot_size=1.0)
    cfg = load_config(
        overrides={
            "mode": "testnet",
            "data_dir": str(tmp_path / "data"),
            "exchange": {"name": "kucoin", "market_type": "usdt_swap", "use_native_kucoin": True},
            "recovery": {"block_entries_until_reconciled": False},
            "entry": {"type": "limit"},
            "signals": {"strategy_deny": []},
            "safety": {"stop_distance_max_pct": 50.0},
            "risk": {"max_stop_distance_pct": 50.0, "max_entries_per_hour": 50},
        }
    )
    mgr = ExecutionManager(cfg, ad, conn)
    mgr.start()
    mgr.mark_reconciled()
    sig = _bonk_signal()
    out = mgr.handle_signal_opened(sig)
    assert out.get("ok") is True, out
    assert mgr._symbol_by_signal["bonk1"] == "1000BONK/USDT"
    pos = storage.get_position(conn, "bonk1")
    assert pos and pos["symbol"] == "1000BONK/USDT"
    assert posted
    body = posted[0]
    assert body.get("symbol") == "1000BONKUSDTM"
    assert float(body.get("price") or 0) == pytest.approx(0.002154, rel=1e-4)

    scaled = venue_signal(ad, sig)
    near = mgr._near_entry_block_reason(scaled, "1000BONK/USDT", follow=True)
    assert near is None

    doge = NormalizedSignal(
        id="d1",
        symbol="DOGE/USDT",
        side="long",
        entry=0.1,
        sl=0.09,
        status="open",
        raw={"id": "d1"},
    )
    assert venue_signal(ad, doge).symbol == "DOGE/USDT"


@respx.mock
def test_bonk_sizing_risk_invariant(tmp_path: Path) -> None:
    _mock_futures_guards()
    respx.get(f"{KUCOIN_FUTURES_URL}/api/v1/account-overview").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": "200000",
                "data": {"accountEquity": "50000", "availableBalance": "50000"},
            },
        )
    )
    conn = storage.connect(tmp_path / "s.db")
    storage.init_schema(conn)
    ad = _futures_adapter()
    _prime_bonk_market(ad)
    cfg = load_config(
        overrides={
            "mode": "testnet",
            "data_dir": str(tmp_path / "data"),
            "exchange": {"name": "kucoin", "market_type": "usdt_swap", "use_native_kucoin": True},
            "recovery": {"block_entries_until_reconciled": False},
        }
    )
    mgr = ExecutionManager(cfg, ad, conn)
    mgr.start()
    eq = 50_000.0
    plain = mgr.plan_entry(_bonk_signal(sid="bonk2a"), equity=eq)
    scaled = mgr.plan_entry(venue_signal(ad, _bonk_signal(sid="bonk2b")), equity=eq)
    assert plain.ok and scaled.ok
    assert plain.risk_usdt == pytest.approx(scaled.risk_usdt, rel=1e-6)


@respx.mock
def test_bonk_move_stop_and_site_close(tmp_path: Path) -> None:
    _mock_futures_guards()
    posts: list[dict[str, Any]] = []

    def post_orders(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode())
        posts.append(payload)
        return httpx.Response(200, json={"code": "200000", "data": {"orderId": "sl1"}})

    respx.post(f"{KUCOIN_FUTURES_URL}/api/v1/orders").mock(side_effect=post_orders)
    respx.route(url__regex=rf"^{KUCOIN_FUTURES_URL}/api/v1/.*").mock(
        return_value=httpx.Response(200, json={"code": "200000", "data": {}})
    )

    conn = storage.connect(tmp_path / "s.db")
    storage.init_schema(conn)
    ad = _futures_adapter()
    _prime_bonk_market(ad)
    cfg = load_config(
        overrides={
            "mode": "testnet",
            "data_dir": str(tmp_path / "data"),
            "exchange": {"name": "kucoin", "market_type": "usdt_swap", "use_native_kucoin": True},
            "recovery": {"block_entries_until_reconciled": False},
        }
    )
    mgr = ExecutionManager(cfg, ad, conn)
    mgr.start()
    mgr._symbol_by_signal["bonk3"] = "1000BONK/USDT"
    storage.upsert_position(
        conn,
        signal_id="bonk3",
        symbol="1000BONK/USDT",
        side="short",
        qty=1000.0,
        entry_price=2.154e-3,
        status="open",
        has_stop=True,
    )
    storage.upsert_order(
        conn,
        client_order_id="bonk3-sl",
        exchange_order_id="ex-sl",
        signal_id="bonk3",
        leg="sl",
        symbol="1000BONK/USDT",
        side="buy",
        status="open",
        qty=1000.0,
        filled=0.0,
        price=2.3057e-3,
    )
    move_sig = _bonk_signal(sid="bonk3", sl=2.28e-6)
    res = mgr.handle_move_stop(move_sig)
    assert res.get("ok") is True
    assert res.get("stop") == pytest.approx(2.28e-3)
    stop_posts = [p for p in posts if p.get("stopPrice") is not None]
    assert stop_posts and float(stop_posts[-1]["stopPrice"]) == pytest.approx(0.00228, rel=1e-3)

    mgr.handle_site_close(move_sig, force=True)
    flatten = [p for p in posts if p.get("symbol") == "1000BONKUSDTM" and p.get("type") == "market"]
    assert flatten
