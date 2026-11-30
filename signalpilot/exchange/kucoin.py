"""Native KuCoin REST adapter (spot + USDT-M futures).

Docs: https://www.kucoin.com/docs-new/
Auth: KC-API-SIGN = base64(HMAC-SHA256(timestamp + method + endpoint + body, secret))
      KC-API-PASSPHRASE = base64(HMAC-SHA256(passphrase, secret)) with API key v2+

Sandbox spot: https://openapi-sandbox.kucoin.com
Futures prod: https://api-futures.kucoin.com
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import time
import uuid
from typing import Any, Literal

import httpx

from signalpilot.exchange.adapter import (
    CapabilityError,
    ExchangeError,
    MarketInfo,
    OrderSide,
    OrderType,
    PrecisionResult,
    SandboxUnsupportedError,
)
from signalpilot.exchange.kucoin_capabilities import KuCoinAccountMode, KuCoinRuntimeCaps
from signalpilot.exchange.kucoin_rate import KuCoinRateLimiter
from signalpilot.risk.sizing import floor_to_step

logger = logging.getLogger(__name__)

KUCOIN_SPOT_URL = "https://api.kucoin.com"
KUCOIN_SANDBOX_URL = "https://openapi-sandbox.kucoin.com"
KUCOIN_FUTURES_URL = "https://api-futures.kucoin.com"

UNSUPPORTED = "UNSUPPORTED"


def kucoin_symbol(symbol: str, *, futures: bool) -> str:
    text = symbol.strip().upper()
    if ":" in text:
        text = text.split(":", 1)[0]
    base_quote = text.replace("-", "/").replace("_", "/")
    if "/" not in base_quote:
        if base_quote.endswith("USDT"):
            base_quote = f"{base_quote[:-4]}/USDT"
    if futures:
        base, quote = base_quote.split("/", 1)
        return f"{base}{quote}M" if quote == "USDT" else f"{base}{quote}"
    return base_quote.replace("/", "-")


def kucoin_sign(
    secret: str,
    *,
    timestamp: str,
    method: str,
    endpoint: str,
    body: str,
) -> str:
    raw = f"{timestamp}{method.upper()}{endpoint}{body}"
    digest = hmac.new(secret.encode("utf-8"), raw.encode("utf-8"), hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def kucoin_passphrase(secret: str, passphrase: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), passphrase.encode("utf-8"), hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


class KuCoinAdapter:
    """KuCoin spot or USDT-M futures via REST (no deprecated v1 bulk endpoints)."""

    venue = "kucoin"
    mode: Literal["paper", "testnet", "live"]

    def __init__(
        self,
        *,
        api_key: str | None,
        api_secret: str | None,
        passphrase: str | None = None,
        mode: Literal["testnet", "live"] = "live",
        market_type: Literal["spot", "usdt_swap"] = "spot",
        base_url: str | None = None,
        timeout_seconds: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if mode == "paper":
            raise ExchangeError("Use PaperBroker for paper mode")
        self.mode = mode
        self.market_type = market_type
        self.api_key = api_key
        self.api_secret = api_secret
        self.passphrase = passphrase
        if base_url:
            self.base_url = base_url.rstrip("/")
        elif market_type == "usdt_swap":
            self.base_url = KUCOIN_FUTURES_URL
        elif mode == "testnet":
            self.base_url = KUCOIN_SANDBOX_URL
        else:
            self.base_url = KUCOIN_SPOT_URL
        self._markets: dict[str, MarketInfo] = {}
        self._rate = KuCoinRateLimiter()
        self.caps = KuCoinRuntimeCaps(private_ws=False)
        self._client = httpx.Client(
            base_url=self.base_url,
            timeout=timeout_seconds,
            transport=transport,
        )

    def connect(self) -> None:
        if not self.api_key or not self.api_secret:
            raise ExchangeError("KuCoin requires API key and secret")
        if not self.passphrase:
            raise ExchangeError("KuCoin requires API passphrase (SIGNALPILOT_EXCHANGE_PASSPHRASE)")

    def close(self) -> None:
        self._client.close()

    def supports_client_order_id(self) -> bool:
        return True

    def sync_time(self) -> None:
        path = "/api/v1/timestamp" if self.market_type == "spot" else "/api/v1/timestamp"
        try:
            self._request("GET", path, private=False)
        except Exception:
            logger.debug("kucoin timestamp sync skipped")

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        private: bool = True,
    ) -> Any:
        query = ""
        if params:
            parts = [f"{k}={v}" for k, v in sorted(params.items()) if v is not None]
            query = "?" + "&".join(parts) if parts else ""
        endpoint = path + query
        body_s = json.dumps(body) if body is not None else ""
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if private:
            pool = "futures" if self.market_type == "usdt_swap" else "spot"
            self._rate.acquire(pool)
            if not self.api_key or not self.api_secret:
                raise ExchangeError("KuCoin credentials missing")
            ts = str(int(time.time() * 1000))
            sign = kucoin_sign(
                self.api_secret,
                timestamp=ts,
                method=method,
                endpoint=endpoint,
                body=body_s,
            )
            headers.update(
                {
                    "KC-API-KEY": self.api_key,
                    "KC-API-SIGN": sign,
                    "KC-API-TIMESTAMP": ts,
                    "KC-API-KEY-VERSION": "2",
                }
            )
            if self.passphrase:
                headers["KC-API-PASSPHRASE"] = kucoin_passphrase(self.api_secret, self.passphrase)
        resp = self._client.request(method, endpoint, content=body_s or None, headers=headers)
        if resp.status_code >= 400:
            raise ExchangeError(f"KuCoin HTTP {resp.status_code}: {resp.text[:200]}")
        payload = resp.json()
        if isinstance(payload, dict) and payload.get("code") not in ("200000", 200000, None):
            raise ExchangeError(f"KuCoin API {payload.get('code')}: {payload.get('msg')}")
        return payload.get("data") if isinstance(payload, dict) else payload

    def load_markets(self) -> dict[str, MarketInfo]:
        if self._markets:
            return dict(self._markets)
        if self.market_type == "spot":
            data = self._request("GET", "/api/v2/symbols", private=False) or []
            for item in data:
                if not item.get("enableTrading"):
                    continue
                sym = f"{item['baseCurrency']}/{item['quoteCurrency']}"
                self._markets[sym] = MarketInfo(
                    symbol=sym,
                    base=item["baseCurrency"],
                    quote=item["quoteCurrency"],
                    amount_precision=int(item.get("baseIncrement", "0.0001").count("0") or 4),
                    min_amount=float(item.get("baseMinSize") or 0),
                    min_cost=float(item.get("quoteMinSize") or 0),
                    active=True,
                )
        else:
            data = self._request("GET", "/api/v1/contracts/active", private=False) or []
            for item in data:
                sym = str(item.get("symbol", ""))
                base = sym.replace("USDTM", "")
                ccxt = f"{base}/USDT"
                self._markets[ccxt] = MarketInfo(
                    symbol=ccxt,
                    base=base,
                    quote="USDT",
                    min_amount=float(item.get("lotSize") or 1),
                    active=bool(item.get("status") == "Open"),
                )
        return dict(self._markets)

    def fetch_balance_quote(self, quote: str = "USDT") -> float:
        if self.market_type == "spot":
            accounts = self._request("GET", "/api/v1/accounts", params={"type": "trade"}) or []
            for acc in accounts:
                if str(acc.get("currency")).upper() == quote.upper():
                    return float(acc.get("available") or 0)
            return 0.0
        data = self._request("GET", "/api/v1/account-overview", params={"currency": quote}) or {}
        return float(data.get("availableBalance") or data.get("accountEquity") or 0)

    def fetch_ticker(self, symbol: str) -> dict[str, Any]:
        ks = kucoin_symbol(symbol, futures=self.market_type == "usdt_swap")
        if self.market_type == "spot":
            data = self._request("GET", f"/api/v1/market/orderbook/level1", params={"symbol": ks})
        else:
            data = self._request("GET", "/api/v1/ticker", params={"symbol": ks})
        return {"symbol": symbol, "last": float((data or {}).get("price") or 0)}

    def fetch_position(self, symbol: str) -> dict[str, Any] | None:
        if self.market_type == "spot":
            return None
        ks = kucoin_symbol(symbol, futures=True)
        data = self._request("GET", "/api/v1/position", params={"symbol": ks})
        if not data:
            return None
        qty = float(data.get("currentQty") or 0)
        if qty == 0:
            return None
        return {"symbol": symbol, "contracts": qty, "side": "long" if qty > 0 else "short"}

    def create_order(
        self,
        symbol: str,
        side: OrderSide,
        order_type: OrderType,
        amount: float,
        price: float | None = None,
        *,
        client_order_id: str | None = None,
        reduce_only: bool = False,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        _ = params
        ks = kucoin_symbol(symbol, futures=self.market_type == "usdt_swap")
        cid = client_order_id or uuid.uuid4().hex[:24]
        if self.market_type == "spot":
            body: dict[str, Any] = {
                "clientOid": cid,
                "side": side,
                "symbol": ks,
                "type": order_type,
                "size": str(amount),
            }
            if price is not None and order_type == "limit":
                body["price"] = str(price)
            data = self._request("POST", "/api/v1/orders", body=body)
            oid = (data or {}).get("orderId") if isinstance(data, dict) else data
            return {"id": oid, "clientOrderId": cid, "symbol": symbol, "status": "open", "filled": 0}
        body = {
            "clientOid": cid,
            "side": side,
            "symbol": ks,
            "type": order_type,
            "size": int(amount) if amount == int(amount) else amount,
            "leverage": 1,
            "reduceOnly": reduce_only,
        }
        if price is not None and order_type == "limit":
            body["price"] = str(price)
        data = self._request("POST", "/api/v1/orders", body=body)
        oid = (data or {}).get("orderId") if isinstance(data, dict) else data
        return {"id": oid, "clientOrderId": cid, "symbol": symbol, "status": "open", "filled": 0}

    def fetch_order(
        self, order_id: str, symbol: str | None = None, *, client_order_id: str | None = None
    ) -> dict[str, Any] | None:
        _ = symbol
        if client_order_id:
            path = f"/api/v1/orders/byClientOid?clientOid={client_order_id}"
            if self.market_type == "usdt_swap":
                path = f"/api/v1/orders/byClientOid?clientOid={client_order_id}"
            try:
                data = self._request("GET", path)
            except ExchangeError:
                return None
            return self._normalize_order(data)
        if not order_id:
            return None
        try:
            data = self._request("GET", f"/api/v1/orders/{order_id}")
        except ExchangeError:
            return None
        return self._normalize_order(data)

    def fetch_open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"status": "active"}
        if symbol and self.market_type == "spot":
            params["symbol"] = kucoin_symbol(symbol, futures=False)
        data = self._request("GET", "/api/v1/orders", params=params) or {}
        items = data.get("items") if isinstance(data, dict) else data
        if not isinstance(items, list):
            return []
        return [self._normalize_order(x) for x in items if x]

    def cancel_order(
        self, order_id: str, symbol: str | None = None, *, client_order_id: str | None = None
    ) -> dict[str, Any]:
        _ = symbol
        if client_order_id:
            self._request("DELETE", f"/api/v1/orders/client-order/{client_order_id}")
        elif order_id:
            self._request("DELETE", f"/api/v1/orders/{order_id}")
        return {"id": order_id or client_order_id, "status": "cancelled"}

    def set_leverage_and_margin(
        self, symbol: str, leverage: int, margin_mode: Literal["isolated", "cross"]
    ) -> None:
        if self.market_type == "spot":
            raise CapabilityError("KuCoin spot does not support set_leverage")
        ks = kucoin_symbol(symbol, futures=True)
        self._request(
            "POST",
            "/api/v1/position/margin/auto-deposit-status",
            body={"symbol": ks, "status": margin_mode != "isolated"},
        )
        self._request("POST", "/api/v1/position/margin/change-margin-mode", body={"symbol": ks, "marginMode": margin_mode})
        self._request(
            "POST",
            "/api/v1/position/margin/leverage",
            body={"symbol": ks, "leverage": leverage},
        )

    def place_protective_stop(
        self,
        symbol: str,
        side: OrderSide,
        amount: float,
        stop_price: float,
        *,
        client_order_id: str | None = None,
        reduce_only: bool = True,
    ) -> dict[str, Any]:
        if self.market_type == "spot":
            return self._spot_stop(symbol, side, amount, stop_price, client_order_id, stop_type="loss")
        return self._futures_stop(symbol, side, amount, stop_price, client_order_id, reduce_only)

    def place_take_profit(
        self,
        symbol: str,
        side: OrderSide,
        amount: float,
        tp_price: float,
        *,
        client_order_id: str | None = None,
        reduce_only: bool = True,
    ) -> dict[str, Any]:
        if self.market_type == "spot":
            return self._spot_stop(symbol, side, amount, tp_price, client_order_id, stop_type="entry")
        return self._futures_stop(symbol, side, amount, tp_price, client_order_id, reduce_only, take_profit=True)

    def _spot_stop(
        self,
        symbol: str,
        side: OrderSide,
        amount: float,
        price: float,
        client_order_id: str | None,
        *,
        stop_type: str,
    ) -> dict[str, Any]:
        ks = kucoin_symbol(symbol, futures=False)
        cid = client_order_id or uuid.uuid4().hex[:24]
        body = {
            "clientOid": cid,
            "symbol": ks,
            "side": side,
            "stopPrice": str(price),
            "type": "market",
            "stop": stop_type,
            "size": str(amount),
        }
        data = self._request("POST", "/api/v1/stop-order", body=body)
        return {"id": (data or {}).get("orderId"), "clientOrderId": cid, "status": "open"}

    def _futures_stop(
        self,
        symbol: str,
        side: OrderSide,
        amount: float,
        price: float,
        client_order_id: str | None,
        reduce_only: bool,
        *,
        take_profit: bool = False,
    ) -> dict[str, Any]:
        ks = kucoin_symbol(symbol, futures=True)
        cid = client_order_id or uuid.uuid4().hex[:24]
        body: dict[str, Any] = {
            "clientOid": cid,
            "symbol": ks,
            "side": side,
            "type": "market",
            "size": amount,
            "reduceOnly": reduce_only,
            "stopPriceType": "MP",
            "stopPrice": str(price),
        }
        if take_profit:
            body["stop"] = "up" if side == "sell" else "down"
        else:
            body["stop"] = "down" if side == "sell" else "up"
        data = self._request("POST", "/api/v1/orders", body=body)
        return {"id": (data or {}).get("orderId"), "clientOrderId": cid, "status": "open"}

    def amount_to_precision(self, symbol: str, amount: float, price: float) -> PrecisionResult:
        _ = price
        markets = self.load_markets()
        info = markets.get(symbol)
        if info is None:
            return PrecisionResult(ok=False, reject_reason="unknown_symbol")
        step = info.amount_step or (10 ** -(info.amount_precision or 4))
        floored = floor_to_step(amount, float(step))
        if floored < info.min_amount:
            return PrecisionResult(ok=False, reject_reason="below_min_amount")
        return PrecisionResult(ok=True, amount=floored)

    def price_to_precision(self, symbol: str, price: float) -> PrecisionResult:
        markets = self.load_markets()
        info = markets.get(symbol)
        if info is None:
            return PrecisionResult(ok=False, reject_reason="unknown_symbol")
        step = info.price_step or (10 ** -(info.price_precision or 2))
        floored = floor_to_step(price, float(step))
        return PrecisionResult(ok=True, price=floored)

    def _normalize_order(self, data: Any) -> dict[str, Any]:
        if not isinstance(data, dict):
            return {}
        status = str(data.get("status") or data.get("isActive") or "unknown").lower()
        if status in ("active", "open", "true"):
            status = "open"
        return {
            "id": data.get("id") or data.get("orderId"),
            "clientOrderId": data.get("clientOid"),
            "symbol": data.get("symbol"),
            "status": status,
            "filled": float(data.get("dealSize") or data.get("filledSize") or 0),
            "average": data.get("price") or data.get("dealPrice"),
        }

    def detect_account_mode(self) -> KuCoinAccountMode:
        """Classify classic vs UTA from account summary; never fakes UTA."""
        from signalpilot.exchange.kucoin_capabilities import KuCoinAccountMode

        try:
            if self.market_type == "usdt_swap":
                data = self._request("GET", "/api/v1/account-overview") or {}
                if data.get("accountType") == "UTA" or data.get("unified") is True:
                    self.caps = KuCoinRuntimeCaps(
                        account_mode=KuCoinAccountMode.uta,
                        margin_mode=self.caps.margin_mode,
                        position_mode=self.caps.position_mode,
                        contract_multiplier=self.caps.contract_multiplier,
                        private_ws=self.caps.private_ws,
                    )
                    return KuCoinAccountMode.uta
            else:
                data = self._request("GET", "/api/v1/accounts", params={"type": "trade"}) or []
                if isinstance(data, list) and data and data[0].get("accountType") == "UTA":
                    self.caps = KuCoinRuntimeCaps(
                        account_mode=KuCoinAccountMode.uta,
                        margin_mode=self.caps.margin_mode,
                    )
                    return KuCoinAccountMode.uta
        except ExchangeError:
            pass
        self.caps = KuCoinRuntimeCaps(account_mode=KuCoinAccountMode.classic)
        return KuCoinAccountMode.classic

    def set_position_mode(self, *, hedge: bool) -> None:
        from signalpilot.exchange.kucoin_capabilities import KuCoinPositionMode

        if self.market_type != "usdt_swap":
            raise CapabilityError(f"{UNSUPPORTED}:hedge_mode_on_spot")
        if hedge:
            try:
                self._request(
                    "POST",
                    "/api/v2/position/switchPositionMode",
                    body={"symbol": "XBTUSDTM", "mode": "1"},
                )
            except ExchangeError as exc:
                raise CapabilityError(f"{UNSUPPORTED}:hedge_mode") from exc
        mode = KuCoinPositionMode.hedge if hedge else KuCoinPositionMode.one_way
        self.caps = KuCoinRuntimeCaps(
            account_mode=self.caps.account_mode,
            position_mode=mode,
            margin_mode=self.caps.margin_mode,
            contract_multiplier=self.caps.contract_multiplier,
            private_ws=self.caps.private_ws,
            reduce_only=self.caps.reduce_only,
        )

    def contract_multiplier(self, symbol: str) -> float:
        markets = self.load_markets()
        info = markets.get(symbol)
        if info is None:
            return 1.0
        if self.market_type == "usdt_swap":
            data = self._request("GET", "/api/v1/contracts/" + kucoin_symbol(symbol, futures=True), private=False)
            if isinstance(data, dict) and data.get("multiplier") is not None:
                return float(data["multiplier"])
        return 1.0

    def reconcile(self) -> dict[str, Any]:
        """REST reconcile snapshot (WS is additive)."""
        resolved = {
            "open_orders": len(self.fetch_open_orders()),
            "account_mode": self.detect_account_mode().value,
        }
        try:
            resolved["balance_usdt"] = self.fetch_balance_quote("USDT")
        except ExchangeError:
            resolved["balance_usdt"] = None
        return resolved


def unsupported_native_feature(name: str) -> str:
    return f"{UNSUPPORTED}:{name}"