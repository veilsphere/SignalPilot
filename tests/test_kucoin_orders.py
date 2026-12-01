"""KuCoin order path: create/fetch/cancel/normalize/symbol (spot + usdt_swap)."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from signalpilot.exchange.kucoin import (
    KUCOIN_FUTURES_URL,
    KUCOIN_SPOT_URL,
    KuCoinAdapter,
    kucoin_symbol,
)


def _prime_market(ad: KuCoinAdapter, symbol: str = "BTC/USDT", *, futures: bool = False) -> None:
    from signalpilot.exchange.adapter import MarketInfo

    base, _, quote = symbol.partition("/")
    if futures:
        info = MarketInfo(
            symbol=symbol,
            base=base or "BTC",
            quote=quote or "USDT",
            amount_increment="1",
            price_increment="0.1",
            amount_step=1,
            price_step=0.1,
            min_amount=1,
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
    raw = {
        "orderId": "fut-avg-1",
        "symbol": "XBTUSDTM",
        "isActive": False,
        "cancelExist": False,
        "filledSize": "2",
        "dealValue": "120000",
        "price": "0",
        "avgDealPrice": "0",
        "size": "2",
    }
    out = ad._normalize_order(raw)
    assert out["status"] == "closed"
    assert out["filled"] == pytest.approx(2.0)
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
    assert mi.amount_step == 1
    assert mi.price_step == 0.1
    assert mi.base == "BTC"
    mark = 60_000.0
    min_notional = ad.min_order_notional("BTC/USDT", mark_price=mark)
    assert min_notional == pytest.approx(60.0)
    assert min_notional > 5.0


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
    ad.create_order("BTC/USDT", "buy", "market", 1)
    assert body_seen is not None
    assert body_seen["symbol"] == "XBTUSDTM"
    assert body_seen["leverage"] == 1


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
    ad.create_order("BTC/USDT", "buy", "market", 1, params={"marginMode": "CROSS"})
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
