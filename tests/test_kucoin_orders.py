"""KuCoin order path: create/fetch/cancel/normalize/symbol (spot + usdt_swap)."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from signalpilot.exchange.adapter import CapabilityError, ExchangeError
from signalpilot.exchange.kucoin import (
    KUCOIN_FUTURES_URL,
    KUCOIN_SPOT_URL,
    KuCoinAdapter,
    kucoin_symbol,
)
from signalpilot.exchange.kucoin_capabilities import KuCoinPositionMode


def _mock_futures_guards() -> None:
    respx.get(f"{KUCOIN_FUTURES_URL}/api/v2/position/getPositionMode").mock(
        return_value=httpx.Response(200, json={"code": "200000", "data": {"positionMode": 0}})
    )


def _prime_market(
    ad: KuCoinAdapter,
    symbol: str = "BTC/USDT",
    *,
    futures: bool = False,
    multiplier: float = 0.001,
    lot_size: float = 1,
) -> None:
    from signalpilot.exchange.adapter import MarketInfo

    base, _, quote = symbol.partition("/")
    if futures:
        base_step = lot_size * multiplier
        ad._contract_meta[symbol] = {
            "venue_symbol": kucoin_symbol(symbol, futures=True),
            "lotSize": lot_size,
            "tickSize": 0.1,
            "multiplier": multiplier,
        }
        info = MarketInfo(
            symbol=symbol,
            base=base or "BTC",
            quote=quote or "USDT",
            amount_increment=str(base_step),
            price_increment="0.1",
            amount_step=base_step,
            price_step=0.1,
            min_amount=base_step,
            contract_multiplier=multiplier,
        )
    else:
        info = MarketInfo(
            symbol=symbol,
            base=base or "BTC",
            quote=quote or "USDT",
            amount_increment="0.00000001",
            price_increment="0.1",
            amount_step=0.00000001,
            price_step=0.1,
            min_amount=0.00001,
        )
    ad._markets[symbol] = info


def _spot_adapter() -> KuCoinAdapter:
    ad = KuCoinAdapter(
        api_key="k",
        api_secret="s",
        passphrase="p",
        mode="live",
        market_type="spot",
    )
    ad.connect()
    return ad


def _futures_adapter() -> KuCoinAdapter:
    _mock_futures_guards()
    ad = KuCoinAdapter(
        api_key="k",
        api_secret="s",
        passphrase="p",
        mode="live",
        market_type="usdt_swap",
    )
    ad.connect()
    return ad


def test_kucoin_symbol_btc_futures_maps_xbt() -> None:
    assert kucoin_symbol("BTC/USDT", futures=True) == "XBTUSDTM"
    assert kucoin_symbol("XBT/USDT", futures=True) == "XBTUSDTM"


@respx.mock
def test_normalize_order_futures_average_from_deal_value_without_deal_funds() -> None:
    ad = _futures_adapter()
    _prime_market(ad, "BTC/USDT", futures=True)
    raw = {
        "orderId": "fut-avg-1",
        "symbol": "XBTUSDTM",
        "isActive": False,
        "cancelExist": False,
        "filledSize": "2",
        "dealValue": "120",
        "price": "0",
        "avgDealPrice": "0",
        "size": "2",
    }
    out = ad._normalize_order(raw)
    assert out["status"] == "closed"
    assert out["filled"] == pytest.approx(0.002)
    assert out["average"] == pytest.approx(60_000.0)
    assert out["symbol"] == "BTC/USDT"


@respx.mock
def test_normalize_order_status_average_symbol() -> None:
    ad = _spot_adapter()
    raw = {
        "id": "o1",
        "clientOid": "c1",
        "symbol": "BTC-USDT",
        "isActive": False,
        "cancelExist": False,
        "dealSize": "0.01",
        "dealFunds": "600.5",
        "price": "0",
        "size": "0.01",
    }
    out = ad._normalize_order(raw)
    assert out["status"] == "closed"
    assert out["filled"] == pytest.approx(0.01)
    assert out["average"] == pytest.approx(600.5 / 0.01)
    assert out["symbol"] == "BTC/USDT"

    fut = {
        "orderId": "f1",
        "symbol": "XBTUSDTM",
        "isActive": False,
        "cancelExist": True,
    }
    out2 = ad._normalize_order(fut)
    assert out2["status"] == "cancelled"
    assert out2["symbol"] == "BTC/USDT"


@respx.mock
def test_normalize_order_spot_unfilled_limit_average_is_none() -> None:
    ad = _spot_adapter()
    raw = {
        "id": "spot-open-1",
        "symbol": "BTC-USDT",
        "isActive": True,
        "cancelExist": False,
        "price": "60217.7",
        "size": "0.001",
        "dealSize": "0",
        "dealFunds": "0",
        "avgDealPrice": "0",
    }
    out = ad._normalize_order(raw)
    assert out["status"] == "open"
    assert out["filled"] == pytest.approx(0.0)
    assert out["average"] is None
    assert out["symbol"] == "BTC/USDT"


@respx.mock
def test_normalize_order_futures_unfilled_limit_average_is_none() -> None:
    ad = _futures_adapter()
    raw = {
        "orderId": "fut-open-1",
        "symbol": "DYMUSDTM",
        "isActive": True,
        "cancelExist": False,
        "price": "0.00989",
        "size": "10",
        "filledSize": "0",
        "dealValue": "0",
        "avgDealPrice": "0",
    }
    out = ad._normalize_order(raw)
    assert out["status"] == "open"
    assert out["filled"] == pytest.approx(0.0)
    assert out["average"] is None
    assert out["symbol"] == "DYM/USDT"


@respx.mock
def test_create_order_spot_market_fetches_filled_state() -> None:
    order_id = "spot-filled-1"
    client_oid = "cid-spot-1"

    def post_orders(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["type"] == "market"
        return httpx.Response(200, json={"code": "200000", "data": {"orderId": order_id}})

    respx.post(f"{KUCOIN_SPOT_URL}/api/v1/orders").mock(side_effect=post_orders)
    respx.get(f"{KUCOIN_SPOT_URL}/api/v1/orders/{order_id}").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": "200000",
                "data": {
                    "id": order_id,
                    "clientOid": client_oid,
                    "symbol": "BTC-USDT",
                    "isActive": False,
                    "dealSize": "0.001",
                    "dealFunds": "65.0",
                    "price": "0",
                    "size": "0.001",
                },
            },
        )
    )

    ad = _spot_adapter()
    _prime_market(ad, "BTC/USDT")
    result = ad.create_order(
        "BTC/USDT",
        "buy",
        "market",
        0.001,
        client_order_id=client_oid,
    )
    assert result["status"] == "closed"
    assert result["filled"] == pytest.approx(0.001)
    assert result["average"] == pytest.approx(65000.0)
    assert result["symbol"] == "BTC/USDT"
    assert result["id"] == order_id


@respx.mock
def test_create_order_spot_retries_fetch_on_first_404() -> None:
    order_id = "spot-retry-1"
    calls = {"n": 0}

    respx.post(f"{KUCOIN_SPOT_URL}/api/v1/orders").mock(
        return_value=httpx.Response(200, json={"code": "200000", "data": {"orderId": order_id}})
    )

    def get_order(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(404, text='{"code":"404"}')
        return httpx.Response(
            200,
            json={
                "code": "200000",
                "data": {
                    "id": order_id,
                    "symbol": "BTC-USDT",
                    "isActive": False,
                    "dealSize": "0.01",
                    "dealFunds": "100",
                    "price": "0",
                },
            },
        )

    respx.get(f"{KUCOIN_SPOT_URL}/api/v1/orders/{order_id}").mock(side_effect=get_order)

    ad = _spot_adapter()
    _prime_market(ad, "BTC/USDT")
    result = ad.create_order("BTC/USDT", "buy", "market", 0.01)
    assert calls["n"] >= 2
    assert result["status"] == "closed"
    assert result["filled"] == pytest.approx(0.01)


@respx.mock
def test_create_order_spot_no_invented_fills_when_fetch_missing() -> None:
    order_id = "spot-miss-1"
    respx.post(f"{KUCOIN_SPOT_URL}/api/v1/orders").mock(
        return_value=httpx.Response(200, json={"code": "200000", "data": {"orderId": order_id}})
    )
    respx.get(f"{KUCOIN_SPOT_URL}/api/v1/orders/{order_id}").mock(
        return_value=httpx.Response(404, text='{"code":"404"}')
    )
    ad = _spot_adapter()
    _prime_market(ad, "BTC/USDT")
    result = ad.create_order("BTC/USDT", "buy", "market", 0.01)
    assert result["status"] == "open"
    assert result["filled"] == 0
    assert result.get("average") is None


@respx.mock
def test_fetch_order_spot_client_oid_uses_classic_path_and_id_fallback() -> None:
    oid = "by-id-1"
    cid = "client-classic-1"
    hits: list[str] = []

    def route(request: httpx.Request) -> httpx.Response:
        hits.append(request.url.path)
        if request.url.path == f"/api/v1/order/client-order/{cid}":
            return httpx.Response(400, text='{"code":"400","msg":"gone"}')
        if request.url.path == f"/api/v1/orders/{oid}":
            return httpx.Response(
                200,
                json={
                    "code": "200000",
                    "data": {
                        "id": oid,
                        "clientOid": cid,
                        "symbol": "BTC-USDT",
                        "isActive": False,
                        "dealSize": "0.1",
                        "dealFunds": "500",
                        "price": "0",
                    },
                },
            )
        return httpx.Response(404)

    respx.route(url__regex=rf"^{KUCOIN_SPOT_URL}/api/v1/.*").mock(side_effect=route)

    ad = _spot_adapter()
    out = ad.fetch_order(oid, "BTC/USDT", client_order_id=cid)
    assert out is not None
    assert out["id"] == oid
    assert f"/api/v1/order/client-order/{cid}" in hits
    assert f"/api/v1/orders/{oid}" in hits
    assert not any("orders/byClientOid" in h for h in hits)


@respx.mock
def test_fetch_order_futures_by_client_oid() -> None:
    cid = "fut-cid-1"
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["query"] = str(request.url.query)
        return httpx.Response(
            200,
            json={
                "code": "200000",
                "data": {
                    "orderId": "foid",
                    "clientOid": cid,
                    "symbol": "XBTUSDTM",
                    "isActive": True,
                    "size": 1,
                },
            },
        )

    respx.get(f"{KUCOIN_FUTURES_URL}/api/v1/orders/byClientOid").mock(side_effect=handler)

    ad = _futures_adapter()
    out = ad.fetch_order("", client_order_id=cid)
    assert captured["path"] == "/api/v1/orders/byClientOid"
    assert f"clientOid={cid}" in captured["query"]
    assert out is not None
    assert out["status"] == "open"
    assert out["symbol"] == "BTC/USDT"


@respx.mock
def test_load_markets_futures_xbt_alias_and_min_notional() -> None:
    respx.get(f"{KUCOIN_FUTURES_URL}/api/v1/contracts/active").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": "200000",
                "data": [
                    {
                        "symbol": "XBTUSDTM",
                        "multiplier": 0.001,
                        "lotSize": 1,
                        "tickSize": 0.1,
                        "status": "Open",
                    }
                ],
            },
        )
    )
    ad = _futures_adapter()
    markets = ad.load_markets()
    assert "BTC/USDT" in markets
    assert "XBT/USDT" in markets
    mi = markets["BTC/USDT"]
    assert mi.amount_step == pytest.approx(0.001)
    assert mi.contract_multiplier == pytest.approx(0.001)
    assert mi.price_step == 0.1
    assert mi.base == "BTC"
    mark = 60_000.0
    min_notional = ad.min_order_notional("BTC/USDT", mark_price=mark)
    assert min_notional == pytest.approx(60.0)
    assert min_notional > 5.0


@respx.mock
def test_load_markets_futures_skips_contract_without_multiplier() -> None:
    respx.get(f"{KUCOIN_FUTURES_URL}/api/v1/contracts/active").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": "200000",
                "data": [
                    {"symbol": "ZECUSDTM", "lotSize": 1, "tickSize": 0.01, "status": "Open"},
                    {
                        "symbol": "XBTUSDTM",
                        "multiplier": 0.001,
                        "lotSize": 1,
                        "tickSize": 0.1,
                        "status": "Open",
                    },
                ],
            },
        )
    )
    ad = _futures_adapter()
    markets = ad.load_markets()
    assert "BTC/USDT" in markets
    assert all("ZEC" not in sym for sym in markets)


@respx.mock
def test_cancel_order_spot_client_oid_singular_path() -> None:
    cid = "cancel-spot-cid"
    paths: list[str] = []

    def del_route(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(200, json={"code": "200000", "data": {}})

    respx.delete(url__regex=rf"^{KUCOIN_SPOT_URL}/api/v1/.*").mock(side_effect=del_route)
    ad = _spot_adapter()
    ad.cancel_order("", client_order_id=cid)
    assert paths == [f"/api/v1/order/client-order/{cid}"]


@respx.mock
def test_cancel_order_futures_client_oid_requires_symbol() -> None:
    cid = "cancel-fut-cid"
    captured: dict[str, str] = {}

    def del_route(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["query"] = str(request.url.query)
        return httpx.Response(200, json={"code": "200000", "data": {}})

    respx.delete(url__regex=rf"^{KUCOIN_FUTURES_URL}/api/v1/.*").mock(side_effect=del_route)
    ad = _futures_adapter()
    ad.cancel_order("", symbol="BTC/USDT", client_order_id=cid)
    assert captured["path"] == f"/api/v1/orders/client-order/{cid}"
    assert "symbol=XBTUSDTM" in captured["query"]


@respx.mock
def test_futures_create_order_body_leverage_and_symbol() -> None:
    body_seen: dict | None = None

    def post_orders(request: httpx.Request) -> httpx.Response:
        nonlocal body_seen
        body_seen = json.loads(request.content)
        return httpx.Response(200, json={"code": "200000", "data": {"orderId": "f1"}})

    respx.post(f"{KUCOIN_FUTURES_URL}/api/v1/orders").mock(side_effect=post_orders)
    respx.get(f"{KUCOIN_FUTURES_URL}/api/v1/orders/f1").mock(
        return_value=httpx.Response(404, text='{"code":"404"}')
    )

    ad = _futures_adapter()
    _prime_market(ad, "BTC/USDT", futures=True)
    ad.create_order("BTC/USDT", "buy", "market", 0.001)
    assert body_seen is not None
    assert body_seen["symbol"] == "XBTUSDTM"
    assert body_seen["leverage"] == 1
    assert body_seen["marginMode"] == "ISOLATED"
    assert body_seen["positionSide"] == "BOTH"
    assert body_seen["reduceOnly"] is False
    assert body_seen["size"] == 1


@respx.mock
def test_futures_create_order_margin_mode_from_params() -> None:
    body_seen: dict | None = None

    def post_orders(request: httpx.Request) -> httpx.Response:
        nonlocal body_seen
        body_seen = json.loads(request.content)
        return httpx.Response(200, json={"code": "200000", "data": {"orderId": "f2"}})

    respx.post(f"{KUCOIN_FUTURES_URL}/api/v1/orders").mock(side_effect=post_orders)
    respx.get(f"{KUCOIN_FUTURES_URL}/api/v1/orders/f2").mock(
        return_value=httpx.Response(404, text='{"code":"404"}')
    )

    ad = _futures_adapter()
    _prime_market(ad, "BTC/USDT", futures=True)
    ad.create_order("BTC/USDT", "buy", "market", 0.001, params={"marginMode": "CROSS"})
    assert body_seen is not None
    assert body_seen["symbol"] == "XBTUSDTM"
    assert body_seen["leverage"] == 1
    assert body_seen["marginMode"] == "CROSS"


@respx.mock
def test_get_margin_mode_official_path_and_symbol() -> None:
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["query"] = str(request.url.query)
        return httpx.Response(
            200,
            json={"code": "200000", "data": {"symbol": "XBTUSDTM", "marginMode": "CROSS"}},
        )

    respx.get(f"{KUCOIN_FUTURES_URL}/api/v2/position/getMarginMode").mock(side_effect=handler)

    ad = _futures_adapter()
    assert ad.get_margin_mode("BTC/USDT") == "CROSS"
    assert captured["path"] == "/api/v2/position/getMarginMode"
    assert "symbol=XBTUSDTM" in captured["query"]


@respx.mock
def test_set_leverage_and_margin_official_paths() -> None:
    bodies: list[tuple[str, dict]] = []

    def post_handler(request: httpx.Request) -> httpx.Response:
        bodies.append((request.url.path, json.loads(request.content or b"{}")))
        return httpx.Response(200, json={"code": "200000", "data": {}})

    respx.post(url__regex=rf"^{KUCOIN_FUTURES_URL}/api/v2/.*").mock(side_effect=post_handler)

    ad = _futures_adapter()
    ad.set_leverage_and_margin("BTC/USDT", 5, "cross")
    paths = [p for p, _ in bodies]
    assert "/api/v2/position/changeMarginMode" in paths
    assert "/api/v2/changeCrossUserLeverage" in paths
    assert not any("position/margin" in p for p in paths)

    bodies.clear()
    ad.set_leverage_and_margin("BTC/USDT", 10, "isolated")
    paths2 = [p for p, _ in bodies]
    assert "/api/v2/position/changeMarginMode" in paths2
    assert not any("changeCrossUserLeverage" in p for p in paths2)
    assert not any("position/margin" in p for p in paths2)


@respx.mock
def test_futures_create_order_uses_set_leverage_in_body() -> None:
    body_seen: dict | None = None

    def post_orders(request: httpx.Request) -> httpx.Response:
        nonlocal body_seen
        body_seen = json.loads(request.content)
        return httpx.Response(200, json={"code": "200000", "data": {"orderId": "f3"}})

    respx.post(f"{KUCOIN_FUTURES_URL}/api/v1/orders").mock(side_effect=post_orders)
    respx.get(f"{KUCOIN_FUTURES_URL}/api/v1/orders/f3").mock(
        return_value=httpx.Response(404, text='{"code":"404"}')
    )
    respx.post(url__regex=rf"^{KUCOIN_FUTURES_URL}/api/v2/.*").mock(
        return_value=httpx.Response(200, json={"code": "200000", "data": {}})
    )

    ad = _futures_adapter()
    _prime_market(ad, "BTC/USDT", futures=True)
    ad.create_order("BTC/USDT", "buy", "market", 0.001)
    assert body_seen is not None
    assert body_seen["leverage"] == 1
    assert body_seen["marginMode"] == "ISOLATED"

    ad.set_leverage_and_margin("BTC/USDT", 3, "isolated")
    ad.create_order("BTC/USDT", "buy", "market", 0.001, params={"leverage": 25})
    assert body_seen["leverage"] == 3
    assert body_seen["marginMode"] == "ISOLATED"


@respx.mock
def test_futures_default_leverage_from_constructor() -> None:
    body_seen: dict | None = None

    def post_orders(request: httpx.Request) -> httpx.Response:
        nonlocal body_seen
        body_seen = json.loads(request.content)
        return httpx.Response(200, json={"code": "200000", "data": {"orderId": "f4"}})

    respx.post(f"{KUCOIN_FUTURES_URL}/api/v1/orders").mock(side_effect=post_orders)
    respx.get(f"{KUCOIN_FUTURES_URL}/api/v1/orders/f4").mock(
        return_value=httpx.Response(404, text='{"code":"404"}')
    )

    _mock_futures_guards()
    ad = KuCoinAdapter(
        api_key="k",
        api_secret="s",
        passphrase="p",
        mode="live",
        market_type="usdt_swap",
        default_leverage=3,
        default_margin_mode="isolated",
    )
    ad.connect()
    _prime_market(ad, "BTC/USDT", futures=True)
    ad.create_order("BTC/USDT", "buy", "market", 0.001)
    assert body_seen is not None
    assert body_seen["leverage"] == 3
    assert body_seen["marginMode"] == "ISOLATED"
    ad.place_protective_stop("BTC/USDT", "sell", 0.001, 59000.0)
    assert body_seen["leverage"] == 3
    assert body_seen["marginMode"] == "ISOLATED"
    assert body_seen["reduceOnly"] is True


@respx.mock
def test_set_leverage_and_margin_skips_repeat_isolated_call() -> None:
    paths: list[str] = []

    def post_handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(200, json={"code": "200000", "data": {}})

    respx.post(url__regex=rf"^{KUCOIN_FUTURES_URL}/api/v2/.*").mock(side_effect=post_handler)

    ad = _futures_adapter()
    ad.set_leverage_and_margin("BTC/USDT", 3, "isolated")
    ad.set_leverage_and_margin("BTC/USDT", 3, "isolated")
    assert paths.count("/api/v2/position/changeMarginMode") == 1
    assert not any("changeCrossUserLeverage" in p for p in paths)


@respx.mock
def test_spot_load_markets_sets_ethfi_increments_from_venue() -> None:
    respx.get(f"{KUCOIN_SPOT_URL}/api/v2/symbols").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": "200000",
                "data": [
                    {
                        "symbol": "ETHFI-USDT",
                        "baseCurrency": "ETHFI",
                        "quoteCurrency": "USDT",
                        "enableTrading": True,
                        "baseIncrement": "0.01",
                        "priceIncrement": "0.0001",
                        "quoteIncrement": "0.0001",
                        "baseMinSize": "1",
                        "quoteMinSize": "0.1",
                    }
                ],
            },
        )
    )
    ad = _spot_adapter()
    markets = ad.load_markets()
    mi = markets["ETHFI/USDT"]
    assert mi.amount_increment == "0.01"
    assert mi.price_increment == "0.0001"
    assert mi.min_amount == 1.0
    qty = ad.amount_to_precision("ETHFI/USDT", 19.214315, 1.23)
    assert qty.ok and qty.amount == 19.21
    too_small = ad.amount_to_precision("ETHFI/USDT", 0.5, 1.23)
    assert not too_small.ok and too_small.reject_reason == "below_min_amount"


@respx.mock
@pytest.mark.parametrize(
    ("mult", "base_qty", "expected_lots"),
    [
        (0.001, 0.001, "1"),
        (1.0, 2.0, "2"),
        (10.0, 20.0, "2"),
        (100.0, 500.0, "5"),
        (520000.0, 1_040_000.0, "2"),
    ],
)
def test_futures_base_to_lots_conversion(mult: float, base_qty: float, expected_lots: str) -> None:
    _mock_futures_guards()
    ad = KuCoinAdapter(
        api_key="k", api_secret="s", passphrase="p", mode="live", market_type="usdt_swap"
    )
    ad.connect()
    _prime_market(ad, "COIN/USDT", futures=True, multiplier=mult, lot_size=1)
    lots_s = ad._base_to_lots_payload("COIN/USDT", base_qty)
    assert lots_s == expected_lots


@respx.mock
def test_futures_base_to_lots_fails_without_multiplier() -> None:
    _mock_futures_guards()
    ad = KuCoinAdapter(
        api_key="k", api_secret="s", passphrase="p", mode="live", market_type="usdt_swap"
    )
    ad.connect()
    _prime_market(ad, "COIN/USDT", futures=True, multiplier=1.0)
    ad._contract_meta["COIN/USDT"].pop("multiplier", None)
    with pytest.raises(ExchangeError, match="missing_contract_multiplier"):
        ad._base_to_lots_payload("COIN/USDT", 1.0)


@respx.mock
def test_fetch_balance_futures_uses_account_equity() -> None:
    _mock_futures_guards()
    respx.get(f"{KUCOIN_FUTURES_URL}/api/v1/account-overview").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": "200000",
                "data": {
                    "availableBalance": "42.5",
                    "accountEquity": "999",
                    "availableMargin": "888",
                },
            },
        )
    )
    ad = _futures_adapter()
    assert ad.fetch_balance_quote() == pytest.approx(999)
    assert ad.fetch_available_quote() == pytest.approx(42.5)


@respx.mock
def test_fetch_balance_futures_missing_account_equity() -> None:
    _mock_futures_guards()
    respx.get(f"{KUCOIN_FUTURES_URL}/api/v1/account-overview").mock(
        return_value=httpx.Response(
            200,
            json={"code": "200000", "data": {"availableBalance": "42.5"}},
        )
    )
    ad = _futures_adapter()
    with pytest.raises(ExchangeError, match="accountEquity"):
        ad.fetch_balance_quote("USDT")


@respx.mock
def test_get_position_mode_official_and_hedge_refused() -> None:
    respx.get(f"{KUCOIN_FUTURES_URL}/api/v2/position/getPositionMode").mock(
        return_value=httpx.Response(200, json={"code": "200000", "data": {"positionMode": 1}})
    )
    ad = KuCoinAdapter(
        api_key="k", api_secret="s", passphrase="p", mode="live", market_type="usdt_swap"
    )
    with pytest.raises(CapabilityError, match="hedge"):
        ad.connect()


@respx.mock
def test_protective_stop_rejects_reduce_only_false() -> None:
    ad = _futures_adapter()
    _prime_market(ad, "BTC/USDT", futures=True)
    with pytest.raises(CapabilityError, match="reduce_only"):
        ad.place_protective_stop("BTC/USDT", "sell", 0.001, 50000.0, reduce_only=False)


@respx.mock
def test_futures_stop_order_body_reduce_only_and_isolated() -> None:
    body_seen: dict | None = None

    def post_orders(request: httpx.Request) -> httpx.Response:
        nonlocal body_seen
        body_seen = json.loads(request.content)
        return httpx.Response(200, json={"code": "200000", "data": {"orderId": "s1"}})

    respx.post(f"{KUCOIN_FUTURES_URL}/api/v1/orders").mock(side_effect=post_orders)
    ad = _futures_adapter()
    _prime_market(ad, "BTC/USDT", futures=True)
    ad.place_protective_stop("BTC/USDT", "sell", 0.001, 59000.0)
    assert body_seen is not None
    assert body_seen["reduceOnly"] is True
    assert body_seen["marginMode"] == "ISOLATED"
    assert body_seen["positionSide"] == "BOTH"
    assert body_seen["size"] == 1


@respx.mock
def test_flex_transfer_trade_to_contract_official_body() -> None:
    _mock_futures_guards()
    bodies: list[dict] = []

    def spot_post(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"code": "200000", "data": {"orderId": "t1"}})

    respx.post(f"{KUCOIN_SPOT_URL}/api/v3/accounts/universal-transfer").mock(side_effect=spot_post)
    ad = _futures_adapter()
    ad.flex_transfer_trade_to_contract(10.5, client_order_id="xfer-1")
    assert len(bodies) == 1
    assert bodies[0]["type"] == "INTERNAL"
    assert bodies[0]["fromAccountType"] == "TRADE"
    assert bodies[0]["toAccountType"] == "CONTRACT"
    assert bodies[0]["clientOid"] == "xfer-1"
    assert bodies[0]["amount"] == "10.50000000"
    assert "e" not in bodies[0]["amount"].lower()


@respx.mock
def test_normalize_futures_fill_converts_lots_to_base() -> None:
    ad = _futures_adapter()
    _prime_market(ad, "BTC/USDT", futures=True)
    raw = {
        "orderId": "n1",
        "symbol": "XBTUSDTM",
        "isActive": False,
        "dealSize": "2",
        "dealValue": "120000",
        "size": "2",
    }
    out = ad._normalize_order(raw)
    assert out["filled"] == pytest.approx(0.002)


@respx.mock
def test_fetch_position_converts_lots_to_base() -> None:
    respx.get(f"{KUCOIN_FUTURES_URL}/api/v1/position").mock(
        return_value=httpx.Response(
            200,
            json={"code": "200000", "data": {"symbol": "XBTUSDTM", "currentQty": 3}},
        )
    )
    ad = _futures_adapter()
    _prime_market(ad, "BTC/USDT", futures=True)
    pos = ad.fetch_position("BTC/USDT")
    assert pos is not None
    assert pos["contracts"] == pytest.approx(0.003)


@respx.mock
def test_get_position_mode_parses_official_response() -> None:
    _mock_futures_guards()
    ad = _futures_adapter()
    assert ad.get_position_mode() == KuCoinPositionMode.one_way


@respx.mock
def test_scaled_contract_skip_reason_when_only_1000_market() -> None:
    ad = _futures_adapter()
    _prime_market(ad, "1000BONK/USDT", futures=True, multiplier=1.0, lot_size=1.0)
    assert "BONK/USDT" not in ad._markets
    assert ad.scaled_contract_for("BONK/USDT") == ("1000BONK/USDT", 1000.0)
    reason = ad.scaled_contract_skip_reason("BONK/USDT")
    assert reason == "unsupported_scaled_contract:1000BONKUSDTM"


def test_kucoin_capabilities_reduce_only_true() -> None:
    from signalpilot.exchange.capabilities import get_capabilities

    caps = get_capabilities("kucoin")
    assert caps.usdt_swap is True
    assert caps.reduce_only is True


@respx.mock
def test_cancel_stop_order_spot_uses_official_stop_endpoint() -> None:
    cid = "stop-spot-cid"
    paths: list[str] = []
    queries: list[str] = []

    def del_route(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        queries.append(str(request.url.query))
        return httpx.Response(200, json={"code": "200000", "data": {}})

    respx.delete(url__regex=rf"^{KUCOIN_SPOT_URL}/api/v1/.*").mock(side_effect=del_route)
    ad = _spot_adapter()
    ad.cancel_order("", symbol="BTC/USDT", client_order_id=cid, stop=True)
    assert paths == ["/api/v1/stop-order/cancelOrderByClientOid"]
    assert "clientOid=stop-spot-cid" in queries[0]
    assert "symbol=BTC-USDT" in queries[0]

    paths.clear()
    ad.cancel_order("spot-stop-id", symbol="BTC/USDT", stop=True)
    assert paths == ["/api/v1/stop-order/spot-stop-id"]


@respx.mock
def test_cancel_regular_spot_order_does_not_use_stop_endpoint() -> None:
    cid = "cancel-spot-cid"
    paths: list[str] = []

    def del_route(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(200, json={"code": "200000", "data": {}})

    respx.delete(url__regex=rf"^{KUCOIN_SPOT_URL}/api/v1/.*").mock(side_effect=del_route)
    ad = _spot_adapter()
    ad.cancel_order("", client_order_id=cid, stop=False)
    assert paths == [f"/api/v1/order/client-order/{cid}"]


@respx.mock
def test_cancel_stop_order_futures_uses_orders_delete_endpoint() -> None:
    """Futures untriggered stops cancel via DELETE /api/v1/orders/{orderId}."""
    paths: list[str] = []

    def del_route(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(
            200,
            json={"code": "200000", "data": {"cancelledOrderIds": ["oid-1"]}},
        )

    respx.get(f"{KUCOIN_FUTURES_URL}/api/v1/stopOrders").mock(
        return_value=httpx.Response(
            200,
            json={"code": "200000", "data": {"items": [], "totalPage": 1}},
        )
    )
    respx.get(f"{KUCOIN_FUTURES_URL}/api/v1/orders/oid-1").mock(
        return_value=httpx.Response(404, json={"code": "404", "msg": "Not Found"})
    )
    respx.delete(url__regex=rf"^{KUCOIN_FUTURES_URL}/api/v1/.*").mock(side_effect=del_route)
    ad = _futures_adapter()
    ad.order_fetch_delays_s = ()
    ad.cancel_order("oid-1", symbol="BTC/USDT", client_order_id="cid-1", stop=True)
    assert paths == ["/api/v1/orders/oid-1"]

    paths.clear()
    respx.get(f"{KUCOIN_FUTURES_URL}/api/v1/orders/byClientOid").mock(
        return_value=httpx.Response(404, json={"code": "404", "msg": "Not Found"})
    )
    ad.cancel_order("", symbol="BTC/USDT", client_order_id="cid-2", stop=True)
    assert paths == ["/api/v1/orders/client-order/cid-2"]


@respx.mock
def test_futures_stop_cancel_endpoint_404_is_not_benign() -> None:
    """Wrong-path HTTP 404 must not be treated as a successful cancel."""
    respx.delete(f"{KUCOIN_FUTURES_URL}/api/v1/orders/bad-id").mock(
        return_value=httpx.Response(404, json={"code": "404", "msg": "Not Found"})
    )
    ad = _futures_adapter()
    ad.order_fetch_delays_s = ()
    from signalpilot.exchange.adapter import ExchangeError

    with pytest.raises(ExchangeError):
        ad.cancel_order("bad-id", symbol="BTC/USDT", stop=True)


@respx.mock
def test_futures_stop_cancel_verifies_stop_still_active() -> None:
    respx.delete(f"{KUCOIN_FUTURES_URL}/api/v1/orders/still-there").mock(
        return_value=httpx.Response(
            200,
            json={"code": "200000", "data": {"cancelledOrderIds": ["still-there"]}},
        )
    )
    respx.get(f"{KUCOIN_FUTURES_URL}/api/v1/stopOrders").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": "200000",
                "data": {
                    "items": [
                        {
                            "id": "still-there",
                            "clientOid": "mtbtests1sl0",
                            "status": "Untriggered",
                        }
                    ],
                    "totalPage": 1,
                },
            },
        )
    )
    respx.get(f"{KUCOIN_FUTURES_URL}/api/v1/orders/still-there").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": "200000",
                "data": {"orderId": "still-there", "isActive": True, "status": "open"},
            },
        )
    )
    ad = _futures_adapter()
    ad.order_fetch_delays_s = ()
    ad.stop_cancel_verify_sleeps_s = ()
    from signalpilot.exchange.adapter import ExchangeError

    with pytest.raises(ExchangeError, match="still active"):
        ad.cancel_order("still-there", symbol="BTC/USDT", stop=True)


@respx.mock
def test_fetch_open_orders_includes_futures_stop_orders() -> None:
    respx.get(f"{KUCOIN_FUTURES_URL}/api/v1/orders").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": "200000",
                "data": {
                    "items": [{"orderId": "r1", "clientOid": "reg-1", "isActive": True}],
                },
            },
        )
    )
    respx.get(f"{KUCOIN_FUTURES_URL}/api/v1/stopOrders").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": "200000",
                "data": {
                    "items": [{"id": "s1", "clientOid": "stp-1", "status": "Untriggered"}],
                    "totalPage": 1,
                },
            },
        )
    )
    ad = _futures_adapter()
    rows = ad.fetch_open_orders()
    cids = {r.get("clientOrderId") for r in rows}
    assert "reg-1" in cids
    assert "stp-1" in cids


@respx.mock
def test_futures_short_stop_price_ceils_not_floors() -> None:
    body_seen: dict | None = None

    def post_orders(request: httpx.Request) -> httpx.Response:
        nonlocal body_seen
        body_seen = json.loads(request.content)
        return httpx.Response(200, json={"code": "200000", "data": {"orderId": "s1"}})

    respx.post(f"{KUCOIN_FUTURES_URL}/api/v1/orders").mock(side_effect=post_orders)
    ad = _futures_adapter()
    _prime_market(ad, "BTC/USDT", futures=True)
    # Short SL closes with buy; stop between ticks should ceil (not floor like a long).
    ad.place_protective_stop("BTC/USDT", "buy", 0.001, 91.05)
    assert body_seen is not None
    assert body_seen["stopPrice"] == "91.1"
