"""Native Bitunix spot REST adapter.

Official docs (do not invent endpoints):
- Index: https://www.bitunix.com/api-docs/spots/en_us/
- Sign: https://www.bitunix.com/api-docs/spots/en_us/sign/
- Public: https://www.bitunix.com/api-docs/spots/en_us/public/
- User: https://www.bitunix.com/api-docs/spots/en_us/user/
- Order: https://www.bitunix.com/api-docs/spots/en_us/order/

Base URL: https://openapi.bitunix.com

Verified endpoints used here:
- GET  /api/spot/v1/market/last_price
- GET  /api/spot/v1/common/coin_pair/list
- GET  /api/spot/v1/user/account
- POST /api/spot/v1/order/place_order
- POST /api/spot/v1/order/cancel
- POST /api/spot/v1/order/pending/list
- GET  /api/spot/v1/order/detail

Unverified / not implemented:
- Futures, stop/OCO, reduce-only, clientOrderId on place_order (not in place_order params).
- Testnet/sandbox (not documented on the spot docs pages above).
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import time
from typing import Any, Literal

import httpx

from signalpilot.exchange.markets_cache import increment_string_from_precision
from signalpilot.exchange.adapter import (
    CapabilityError,
    ExchangeError,
    MarketInfo,
    OrderSide,
    OrderType,
    PrecisionResult,
    SandboxUnsupportedError,
)
from signalpilot.risk.sizing import floor_to_step

logger = logging.getLogger(__name__)

BITUNIX_BASE_URL = "https://openapi.bitunix.com"

# Paths cited from official spot docs only.
PATH_LAST_PRICE = "/api/spot/v1/market/last_price"
PATH_COIN_PAIRS = "/api/spot/v1/common/coin_pair/list"
PATH_ACCOUNT = "/api/spot/v1/user/account"
PATH_PLACE_ORDER = "/api/spot/v1/order/place_order"
PATH_CANCEL = "/api/spot/v1/order/cancel"
PATH_PENDING = "/api/spot/v1/order/pending/list"
PATH_ORDER_DETAIL = "/api/spot/v1/order/detail"


def to_bitunix_symbol(symbol: str) -> str:
    """Map CCXT-ish ``BTC/USDT`` or ``BTC/USDT:USDT`` → ``BTCUSDT``."""
    text = symbol.strip().upper().replace("-", "").replace("_", "")
    if ":" in text:
        text = text.split(":", 1)[0]
    return text.replace("/", "")


def from_bitunix_symbol(symbol: str, quote: str = "USDT") -> str:
    """Best-effort reverse map ``BTCUSDT`` → ``BTC/USDT`` when quote is known."""
    sym = symbol.upper()
    q = quote.upper()
    if sym.endswith(q) and len(sym) > len(q):
        return f"{sym[: -len(q)]}/{q}"
    return sym


def compact_json(body: dict[str, Any] | list[Any] | None) -> str:
    """Body string for signing: JSON with spaces removed (official sign docs)."""
    if body is None:
        return ""
    return json.dumps(body, separators=(",", ":"), ensure_ascii=False)


def sorted_query_concat(params: dict[str, Any] | None) -> str:
    """Official example concatenates ``key=value`` pairs with no ``&`` between them.

    See https://www.bitunix.com/api-docs/spots/en_us/sign/ example: ``id=1uid=200``.
    """
    if not params:
        return ""
    parts: list[str] = []
    for key in sorted(params.keys()):
        value = params[key]
        if value is None:
            continue
        parts.append(f"{key}={value}")
    return "".join(parts)


def bitunix_sign(
    *,
    nonce: str,
    timestamp: str,
    api_key: str,
    secret_key: str,
    query_params: dict[str, Any] | None = None,
    body: dict[str, Any] | list[Any] | None = None,
) -> str:
    """Double-SHA256 signature per official Bitunix spot docs."""
    query = sorted_query_concat(query_params)
    body_s = compact_json(body) if body is not None else ""
    digest = hashlib.sha256(f"{nonce}{timestamp}{api_key}{query}{body_s}".encode()).hexdigest()
    return hashlib.sha256(f"{digest}{secret_key}".encode()).hexdigest()


class BitunixAdapter:
    """Spot-only Bitunix REST adapter (native; not via ccxt)."""

    venue = "bitunix"
    mode: Literal["paper", "testnet", "live"]

    def __init__(
        self,
        *,
        api_key: str | None = None,
        api_secret: str | None = None,
        mode: Literal["paper", "testnet", "live"] = "live",
        base_url: str = BITUNIX_BASE_URL,
        timeout_seconds: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if mode == "testnet":
            raise SandboxUnsupportedError(
                "Bitunix spot docs do not document a distinct testnet/sandbox URL; "
                "refusing testnet to avoid hitting production."
            )
        if mode == "paper":
            raise ExchangeError("Use PaperBroker for paper mode, not BitunixAdapter")
        self.mode = mode
        self.api_key = api_key
        self.api_secret = api_secret
        self.base_url = base_url.rstrip("/")
        self._markets: dict[str, MarketInfo] = {}
        self._client = httpx.Client(
            base_url=self.base_url,
            timeout=timeout_seconds,
            transport=transport,
            headers={"Accept": "application/json", "Content-Type": "application/json"},
        )

    def connect(self) -> None:
        if not self.api_key or not self.api_secret:
            raise ExchangeError("Bitunix requires API key and secret for live mode")

    def close(self) -> None:
        self._client.close()

    def supports_client_order_id(self) -> bool:
        # place_order params in official docs do not list clientOrderId.
        return False

    def sync_time(self) -> None:
        # No documented server-time endpoint used here; timestamp is local ms.
        return None

    def _auth_headers(
        self,
        *,
        query_params: dict[str, Any] | None = None,
        body: dict[str, Any] | list[Any] | None = None,
    ) -> dict[str, str]:
        if not self.api_key or not self.api_secret:
            raise ExchangeError("Bitunix credentials missing")
        nonce = secrets.token_hex(16)  # 32 hex chars ≈ 32-bit string requirement
        timestamp = str(int(time.time() * 1000))
        sign = bitunix_sign(
            nonce=nonce,
            timestamp=timestamp,
            api_key=self.api_key,
            secret_key=self.api_secret,
            query_params=query_params,
            body=body,
        )
        return {
            "api-key": self.api_key,
            "nonce": nonce,
            "timestamp": timestamp,
            "sign": sign,
            "Content-Type": "application/json",
        }

    def _raise_api(self, payload: Any, *, http_status: int) -> Any:
        if not isinstance(payload, dict):
            raise ExchangeError(f"Bitunix non-object response HTTP {http_status}")
        code = payload.get("code")
        # Docs show code as number; examples also use string "0".
        if code not in (0, "0", None) and payload.get("success") is not True:
            msg = payload.get("msg") or payload.get("message") or "bitunix_error"
            raise ExchangeError(f"Bitunix error code={code} msg={msg}")
        return payload.get("data")

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        auth: bool = False,
    ) -> Any:
        headers: dict[str, str] = {}
        if auth:
            headers.update(self._auth_headers(query_params=params, body=body))
        response = self._client.request(method, path, params=params, json=body, headers=headers)
        try:
            payload = response.json()
        except Exception as exc:
            raise ExchangeError(
                f"Bitunix invalid JSON HTTP {response.status_code}",
            ) from exc
        if response.status_code >= 400:
            raise ExchangeError(f"Bitunix HTTP {response.status_code}: {payload}")
        return self._raise_api(payload, http_status=response.status_code)

    def load_markets(self) -> dict[str, MarketInfo]:
        # https://www.bitunix.com/api-docs/spots/en_us/public/ — coin_pair/list
        data = self._request("GET", PATH_COIN_PAIRS, auth=False)
        markets: dict[str, MarketInfo] = {}
        if not isinstance(data, list):
            raise ExchangeError("Unexpected coin_pair/list payload")
        for row in data:
            if not isinstance(row, dict):
                continue
            base = str(row.get("base") or "").upper()
            quote = str(row.get("quote") or "").upper()
            if not base or not quote:
                continue
            unified = f"{base}/{quote}"
            bit_sym = f"{base}{quote}"
            try:
                base_prec = int(float(row.get("basePrecision") or 8))
            except (TypeError, ValueError):
                base_prec = 8
            try:
                quote_prec = int(float(row.get("quotePrecision") or 8))
            except (TypeError, ValueError):
                quote_prec = 8
            min_amount = 0.0
            min_cost = 0.0
            try:
                if row.get("minVolume") is not None:
                    min_amount = float(row["minVolume"])
            except (TypeError, ValueError):
                pass
            try:
                if row.get("minPrice") is not None:
                    # Docs label minPrice as "Minimum trading amount" — treat as min cost hint.
                    min_cost = float(row["minPrice"])
            except (TypeError, ValueError):
                pass
            amount_step = 10 ** (-base_prec) if base_prec >= 0 else None
            price_step = 10 ** (-quote_prec) if quote_prec >= 0 else None
            info = MarketInfo(
                symbol=unified,
                base=base,
                quote=quote,
                amount_precision=base_prec,
                price_precision=quote_prec,
                amount_step=amount_step,
                price_step=price_step,
                amount_increment=increment_string_from_precision(base_prec),
                price_increment=increment_string_from_precision(quote_prec),
                min_amount=min_amount,
                min_cost=min_cost,
                active=str(row.get("isOpen", "1")) in ("1", "true", "True"),
            )
            markets[unified] = info
            markets[bit_sym] = info
        self._markets = markets
        return dict(markets)

    def fetch_balance_quote(self, quote: str = "USDT") -> float:
        # https://www.bitunix.com/api-docs/spots/en_us/user/ — GET /user/account
        data = self._request("GET", PATH_ACCOUNT, auth=True)
        if not isinstance(data, list):
            raise ExchangeError("Unexpected account payload")
        total = 0.0
        for row in data:
            if not isinstance(row, dict):
                continue
            if str(row.get("coin", "")).upper() != quote.upper():
                continue
            try:
                total += float(row.get("balance") or 0)
            except (TypeError, ValueError):
                continue
        return total

    def fetch_position(self, symbol: str) -> dict[str, Any] | None:
        # Spot account has no positions endpoint in the cited docs.
        return None

    def fetch_ticker(self, symbol: str) -> dict[str, Any]:
        bit_sym = to_bitunix_symbol(symbol)
        data = self._request("GET", PATH_LAST_PRICE, params={"symbol": bit_sym}, auth=False)
        try:
            last = float(data)
        except (TypeError, ValueError) as exc:
            raise ExchangeError(f"Bad last_price payload: {data!r}") from exc
        return {"symbol": symbol, "last": last, "bid": last, "ask": last}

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
        if reduce_only:
            raise CapabilityError("Bitunix spot docs do not document reduceOnly")
        if client_order_id:
            logger.warning(
                "Bitunix place_order has no documented clientOrderId; ignoring %s",
                client_order_id,
            )
        bit_sym = to_bitunix_symbol(symbol)
        # side: 1 Sell 2 Buy; type: 1 Limit 2 Market
        # https://www.bitunix.com/api-docs/spots/en_us/order/
        body: dict[str, Any] = {
            "side": 2 if side == "buy" else 1,
            "type": 1 if order_type == "limit" else 2,
            "volume": str(amount),
            "symbol": bit_sym,
        }
        if order_type == "limit":
            if price is None:
                raise ExchangeError("limit order requires price")
            body["price"] = str(price)
        # Market orders: docs say volume is quote quantity — caller must pass quote notional.
        data = self._request("POST", PATH_PLACE_ORDER, body=body, auth=True)
        if not isinstance(data, dict):
            raise ExchangeError("Unexpected place_order response")
        return {
            "id": str(data.get("orderId")),
            "clientOrderId": client_order_id,
            "symbol": symbol,
            "side": side,
            "type": order_type,
            "amount": amount,
            "price": price,
            "status": "open" if str(data.get("placeStatus")) == "1" else "rejected",
            "raw": data,
        }

    def fetch_order(
        self, order_id: str, symbol: str | None = None, *, client_order_id: str | None = None
    ) -> dict[str, Any] | None:
        if client_order_id:
            raise CapabilityError("Bitunix has no documented clientOrderId lookup")
        data = self._request(
            "GET", PATH_ORDER_DETAIL, params={"orderId": order_id}, auth=True
        )
        if data is None:
            return None
        if not isinstance(data, dict):
            raise ExchangeError("Unexpected order detail payload")
        return self._normalize_order(data, fallback_symbol=symbol)

    def fetch_open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        if not symbol:
            raise CapabilityError(
                "Bitunix pending/list requires symbol "
                "(https://www.bitunix.com/api-docs/spots/en_us/order/)"
            )
        bit_sym = to_bitunix_symbol(symbol)
        data = self._request("POST", PATH_PENDING, body={"symbol": bit_sym}, auth=True)
        rows: list[Any]
        if isinstance(data, list):
            rows = data
        elif isinstance(data, dict) and isinstance(data.get("data"), list):
            rows = data["data"]
        elif data is None:
            rows = []
        else:
            # Docs are ambiguous on envelope; tolerate single object.
            rows = [data] if isinstance(data, dict) else []
        return [
            self._normalize_order(r, fallback_symbol=symbol)
            for r in rows
            if isinstance(r, dict)
        ]

    def cancel_order(
        self, order_id: str, symbol: str | None = None, *, client_order_id: str | None = None,
        stop: bool = False,
    ) -> dict[str, Any]:
        _ = stop
        if client_order_id:
            raise CapabilityError("Bitunix cancel requires orderId (no clientOrderId in docs)")
        if not symbol:
            raise ExchangeError("Bitunix cancel requires symbol")
        body = {"orderIdList": [{"orderId": order_id, "symbol": to_bitunix_symbol(symbol)}]}
        self._request("POST", PATH_CANCEL, body=body, auth=True)
        return {"id": order_id, "symbol": symbol, "status": "canceled"}

    def set_leverage_and_margin(
        self, symbol: str, leverage: int, margin_mode: Literal["isolated", "cross"]
    ) -> None:
        if leverage != 1:
            raise CapabilityError("Bitunix spot adapter cannot set leverage")
        _ = (symbol, margin_mode)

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
        raise CapabilityError(
            "Bitunix spot docs used here do not document stop-loss order placement"
        )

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
        raise CapabilityError(
            "Bitunix spot docs used here do not document take-profit order placement"
        )

    def amount_to_precision(self, symbol: str, amount: float, price: float) -> PrecisionResult:
        market = self._market(symbol)
        step = market.amount_step
        qty = floor_to_step(amount, step) if step else amount
        if qty <= 0:
            return PrecisionResult(ok=False, reject_reason="below_min_size")
        if market.min_amount and qty < market.min_amount:
            return PrecisionResult(ok=False, reject_reason="below_min_amount")
        if price > 0 and market.min_cost and qty * price < market.min_cost:
            return PrecisionResult(ok=False, reject_reason="below_min_cost")
        return PrecisionResult(ok=True, amount=qty)

    def price_to_precision(self, symbol: str, price: float) -> PrecisionResult:
        market = self._market(symbol)
        step = market.price_step
        px = floor_to_step(price, step) if step else price
        if px <= 0:
            return PrecisionResult(ok=False, reject_reason="invalid_price")
        return PrecisionResult(ok=True, price=px)

    def _market(self, symbol: str) -> MarketInfo:
        if not self._markets:
            self.load_markets()
        info = self._markets.get(symbol) or self._markets.get(to_bitunix_symbol(symbol))
        if info is None:
            raise ExchangeError(f"Unknown Bitunix market: {symbol}")
        return info

    def _normalize_order(
        self, raw: dict[str, Any], *, fallback_symbol: str | None
    ) -> dict[str, Any]:
        status_map = {
            "1": "open",
            "2": "closed",
            "3": "open",  # partially filled
            "4": "canceled",
            "7": "canceled",
        }
        status_raw = str(raw.get("status", ""))
        side_raw = str(raw.get("side", ""))
        side: OrderSide = "sell" if side_raw in ("1", "Sell", "sell") else "buy"
        symbol = fallback_symbol or from_bitunix_symbol(str(raw.get("symbol") or ""))
        try:
            amount = float(raw.get("volume") or raw.get("amount") or 0)
        except (TypeError, ValueError):
            amount = 0.0
        try:
            filled = float(raw.get("dealVolume") or raw.get("dealAmount") or 0)
        except (TypeError, ValueError):
            filled = 0.0
        try:
            price = float(raw.get("price") or 0) or None
        except (TypeError, ValueError):
            price = None
        return {
            "id": str(raw.get("orderId")),
            "clientOrderId": None,
            "symbol": symbol,
            "side": side,
            "type": "market" if str(raw.get("type") or raw.get("orderType")) in ("2",) else "limit",
            "amount": amount,
            "price": price,
            "filled": filled,
            "remaining": max(0.0, amount - filled),
            "status": status_map.get(status_raw, "open"),
            "raw": raw,
        }
