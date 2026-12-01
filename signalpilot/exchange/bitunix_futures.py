"""Native Bitunix USDT-M perpetual futures REST adapter.

Official docs (do not invent endpoints) — index redirects via openapidoc.bitunix.com:
- Sign: https://www.bitunix.com/api-docs/futures/common/sign.html
- Trading pairs: https://www.bitunix.com/api-docs/futures/market/get_trading_pairs.html
- Tickers: https://www.bitunix.com/api-docs/futures/market/get_tickers.html
- Account: https://www.bitunix.com/api-docs/futures/account/get_single_account.html
- Change leverage: https://www.bitunix.com/api-docs/futures/account/change_leverage.html
- Change margin mode: https://www.bitunix.com/api-docs/futures/account/change_margin_mode.html
- Place order: https://www.bitunix.com/api-docs/futures/trade/place_order.html
- Cancel orders: https://www.bitunix.com/api-docs/futures/trade/cancel_orders.html
- Pending orders: https://www.bitunix.com/api-docs/futures/trade/get_pending_orders.html
- Pending positions: https://www.bitunix.com/api-docs/futures/position/get_pending_positions.html
- Place TP/SL: https://www.bitunix.com/api-docs/futures/tp_sl/place_tp_sl_order.html

Base URL: https://fapi.bitunix.com

Unverified / not implemented:
- Distinct testnet/sandbox URL (not documented → refuse testnet).
- History-order detail beyond pending list (use pending + clientId when possible).
"""

from __future__ import annotations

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
from signalpilot.exchange.bitunix import (
    bitunix_sign,
    from_bitunix_symbol,
    to_bitunix_symbol,
)
from signalpilot.risk.sizing import floor_to_step

logger = logging.getLogger(__name__)

BITUNIX_FUTURES_BASE_URL = "https://fapi.bitunix.com"

# Paths cited from official futures docs only.
PATH_TRADING_PAIRS = "/api/v1/futures/market/trading_pairs"
PATH_TICKERS = "/api/v1/futures/market/tickers"
PATH_ACCOUNT = "/api/v1/futures/account"
PATH_CHANGE_LEVERAGE = "/api/v1/futures/account/change_leverage"
PATH_CHANGE_MARGIN_MODE = "/api/v1/futures/account/change_margin_mode"
PATH_PLACE_ORDER = "/api/v1/futures/trade/place_order"
PATH_CANCEL_ORDERS = "/api/v1/futures/trade/cancel_orders"
PATH_PENDING_ORDERS = "/api/v1/futures/trade/get_pending_orders"
PATH_PENDING_POSITIONS = "/api/v1/futures/position/get_pending_positions"
PATH_PLACE_TPSL = "/api/v1/futures/tpsl/place_order"


class BitunixFuturesAdapter:
    """USDT-M perpetual futures adapter for Bitunix (native; not via ccxt)."""

    venue = "bitunix"
    mode: Literal["paper", "testnet", "live"]
    market_type: Literal["usdt_swap"] = "usdt_swap"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        api_secret: str | None = None,
        mode: Literal["paper", "testnet", "live"] = "live",
        base_url: str = BITUNIX_FUTURES_BASE_URL,
        margin_coin: str = "USDT",
        timeout_seconds: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if mode == "testnet":
            raise SandboxUnsupportedError(
                "Bitunix futures docs do not document a distinct testnet/sandbox URL; "
                "refusing testnet to avoid hitting production."
            )
        if mode == "paper":
            raise ExchangeError("Use PaperBroker for paper mode, not BitunixFuturesAdapter")
        self.mode = mode
        self.api_key = api_key
        self.api_secret = api_secret
        self.margin_coin = margin_coin.upper()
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
            raise ExchangeError("Bitunix futures requires API key and secret for live mode")

    def close(self) -> None:
        self._client.close()

    def supports_client_order_id(self) -> bool:
        # Futures place_order documents ``clientId``.
        # https://www.bitunix.com/api-docs/futures/trade/place_order.html
        return True

    def sync_time(self) -> None:
        return None

    def _auth_headers(
        self,
        *,
        query_params: dict[str, Any] | None = None,
        body: dict[str, Any] | list[Any] | None = None,
    ) -> dict[str, str]:
        if not self.api_key or not self.api_secret:
            raise ExchangeError("Bitunix credentials missing")
        nonce = secrets.token_hex(16)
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
            "language": "en-US",
            "Content-Type": "application/json",
        }

    def _raise_api(self, payload: Any, *, http_status: int) -> Any:
        if not isinstance(payload, dict):
            raise ExchangeError(f"Bitunix futures non-object response HTTP {http_status}")
        code = payload.get("code")
        if code not in (0, "0", None) and payload.get("success") is not True:
            msg = payload.get("msg") or payload.get("message") or "bitunix_futures_error"
            raise ExchangeError(f"Bitunix futures error code={code} msg={msg}")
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
                f"Bitunix futures invalid JSON HTTP {response.status_code}",
            ) from exc
        if response.status_code >= 400:
            raise ExchangeError(f"Bitunix futures HTTP {response.status_code}: {payload}")
        return self._raise_api(payload, http_status=response.status_code)

    def _unified_symbol(self, base: str, quote: str) -> str:
        return f"{base}/{quote}:{quote}"

    def load_markets(self) -> dict[str, MarketInfo]:
        # https://www.bitunix.com/api-docs/futures/market/get_trading_pairs.html
        data = self._request("GET", PATH_TRADING_PAIRS, auth=False)
        markets: dict[str, MarketInfo] = {}
        if not isinstance(data, list):
            raise ExchangeError("Unexpected trading_pairs payload")
        for row in data:
            if not isinstance(row, dict):
                continue
            base = str(row.get("base") or "").upper()
            quote = str(row.get("quote") or "").upper()
            raw_sym = str(row.get("symbol") or f"{base}{quote}").upper()
            if not base or not quote:
                continue
            unified = self._unified_symbol(base, quote)
            try:
                base_prec = int(float(row.get("basePrecision") or 4))
            except (TypeError, ValueError):
                base_prec = 4
            try:
                quote_prec = int(float(row.get("quotePrecision") or 2))
            except (TypeError, ValueError):
                quote_prec = 2
            min_amount = 0.0
            try:
                if row.get("minTradeVolume") is not None:
                    min_amount = float(row["minTradeVolume"])
            except (TypeError, ValueError):
                pass
            amount_step = 10 ** (-base_prec) if base_prec >= 0 else None
            price_step = 10 ** (-quote_prec) if quote_prec >= 0 else None
            status = str(row.get("symbolStatus") or "OPEN").upper()
            api_ok = row.get("isApiSupported")
            active = status == "OPEN" and api_ok is not False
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
                min_cost=0.0,
                active=active,
            )
            markets[unified] = info
            markets[raw_sym] = info
            markets[f"{base}/{quote}"] = info
        self._markets = markets
        return dict(markets)

    def fetch_balance_quote(self, quote: str = "USDT") -> float:
        # https://www.bitunix.com/api-docs/futures/account/get_single_account.html
        coin = quote.upper()
        data = self._request(
            "GET", PATH_ACCOUNT, params={"marginCoin": coin}, auth=True
        )
        rows: list[Any]
        if isinstance(data, list):
            rows = data
        elif isinstance(data, dict):
            rows = [data]
        else:
            raise ExchangeError("Unexpected futures account payload")
        for row in rows:
            if not isinstance(row, dict):
                continue
            if str(row.get("marginCoin", "")).upper() != coin:
                continue
            try:
                return float(row.get("available") or 0)
            except (TypeError, ValueError) as exc:
                raise ExchangeError(f"Bad futures available balance for {coin}") from exc
        return 0.0

    def fetch_position(self, symbol: str) -> dict[str, Any] | None:
        # https://www.bitunix.com/api-docs/futures/position/get_pending_positions.html
        bit_sym = to_bitunix_symbol(symbol)
        data = self._request(
            "GET", PATH_PENDING_POSITIONS, params={"symbol": bit_sym}, auth=True
        )
        rows: list[Any]
        if isinstance(data, list):
            rows = data
        elif data is None:
            rows = []
        else:
            rows = [data] if isinstance(data, dict) else []
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                qty = float(row.get("qty") or 0)
            except (TypeError, ValueError):
                qty = 0.0
            if abs(qty) <= 0:
                continue
            side = str(row.get("side") or "").upper()
            return {
                "symbol": symbol,
                "contracts": qty,
                "size": qty,
                "side": side.lower() if side else None,
                "positionId": str(row.get("positionId") or ""),
                "positionMode": str(row.get("positionMode") or ""),
                "marginMode": str(row.get("marginMode") or ""),
                "leverage": row.get("leverage"),
                "entryPrice": row.get("avgOpenPrice"),
                "liquidationPrice": row.get("liqPrice"),
                "unrealizedPnl": row.get("unrealizedPNL"),
                "raw": row,
            }
        return None

    def fetch_ticker(self, symbol: str) -> dict[str, Any]:
        # https://www.bitunix.com/api-docs/futures/market/get_tickers.html
        bit_sym = to_bitunix_symbol(symbol)
        data = self._request("GET", PATH_TICKERS, params={"symbols": bit_sym}, auth=False)
        if not isinstance(data, list) or not data:
            raise ExchangeError(f"No ticker for {bit_sym}")
        row = data[0]
        if not isinstance(row, dict):
            raise ExchangeError(f"Bad ticker payload for {bit_sym}")
        try:
            last = float(row.get("lastPrice") or row.get("last") or 0)
        except (TypeError, ValueError) as exc:
            raise ExchangeError(f"Bad lastPrice: {row!r}") from exc
        try:
            mark = float(row.get("markPrice") or last)
        except (TypeError, ValueError):
            mark = last
        return {
            "symbol": symbol,
            "last": last,
            "mark": mark,
            "bid": last,
            "ask": last,
            "raw": row,
        }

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
        # https://www.bitunix.com/api-docs/futures/trade/place_order.html
        # reduceOnly: documented boolean. tradeSide required only in hedge-mode.
        bit_sym = to_bitunix_symbol(symbol)
        body: dict[str, Any] = {
            "symbol": bit_sym,
            "qty": str(amount),
            "side": "BUY" if side == "buy" else "SELL",
            "orderType": "LIMIT" if order_type == "limit" else "MARKET",
            "reduceOnly": bool(reduce_only),
        }
        if order_type == "limit":
            if price is None:
                raise ExchangeError("limit order requires price")
            body["price"] = str(price)
            body["effect"] = "GTC"
        if client_order_id:
            body["clientId"] = client_order_id

        extra = dict(params or {})
        trade_side = extra.pop("tradeSide", None)
        position_id = extra.pop("positionId", None)
        if reduce_only and trade_side is None and position_id is None:
            # Prefer ONE_WAY reduceOnly; if an open HEDGE position exists, attach CLOSE.
            pos = self.fetch_position(symbol)
            if pos and str(pos.get("positionMode") or "").upper() == "HEDGE":
                trade_side = "CLOSE"
                position_id = pos.get("positionId") or None
                # Docs: close long → side BUY + tradeSide CLOSE; close short → SELL + CLOSE
                pos_side = str(pos.get("side") or "").upper()
                if pos_side == "LONG":
                    body["side"] = "BUY"
                elif pos_side == "SHORT":
                    body["side"] = "SELL"
        if trade_side is not None:
            body["tradeSide"] = str(trade_side).upper()
        if position_id:
            body["positionId"] = str(position_id)
        body.update(extra)

        data = self._request("POST", PATH_PLACE_ORDER, body=body, auth=True)
        if not isinstance(data, dict):
            raise ExchangeError("Unexpected place_order response")
        return {
            "id": str(data.get("orderId")),
            "clientOrderId": data.get("clientId") or client_order_id,
            "symbol": symbol,
            "side": side,
            "type": order_type,
            "amount": amount,
            "price": price,
            "status": "open",
            "reduceOnly": reduce_only,
            "raw": data,
        }

    def fetch_order(
        self, order_id: str, symbol: str | None = None, *, client_order_id: str | None = None
    ) -> dict[str, Any] | None:
        # https://www.bitunix.com/api-docs/futures/trade/get_pending_orders.html
        query: dict[str, Any] = {}
        if symbol:
            query["symbol"] = to_bitunix_symbol(symbol)
        if order_id:
            query["orderId"] = order_id
        if client_order_id:
            query["clientId"] = client_order_id
        data = self._request("GET", PATH_PENDING_ORDERS, params=query or None, auth=True)
        rows = self._orders_from_pending(data)
        for row in rows:
            if order_id and str(row.get("orderId")) == str(order_id):
                return self._normalize_order(row, fallback_symbol=symbol)
            if client_order_id and str(row.get("clientId")) == str(client_order_id):
                return self._normalize_order(row, fallback_symbol=symbol)
        if rows and (order_id or client_order_id):
            return None
        return None

    def fetch_open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        query: dict[str, Any] = {}
        if symbol:
            query["symbol"] = to_bitunix_symbol(symbol)
        data = self._request("GET", PATH_PENDING_ORDERS, params=query or None, auth=True)
        return [
            self._normalize_order(r, fallback_symbol=symbol)
            for r in self._orders_from_pending(data)
        ]

    def cancel_order(
        self, order_id: str, symbol: str | None = None, *, client_order_id: str | None = None,
        stop: bool = False,
    ) -> dict[str, Any]:
        _ = stop
        # https://www.bitunix.com/api-docs/futures/trade/cancel_orders.html
        if not symbol:
            raise ExchangeError("Bitunix futures cancel requires symbol")
        entry: dict[str, Any] = {}
        if order_id:
            entry["orderId"] = order_id
        elif client_order_id:
            entry["clientId"] = client_order_id
        else:
            raise ExchangeError("Bitunix futures cancel requires orderId or clientId")
        body = {"symbol": to_bitunix_symbol(symbol), "orderList": [entry]}
        data = self._request("POST", PATH_CANCEL_ORDERS, body=body, auth=True)
        return {"id": order_id, "clientOrderId": client_order_id, "symbol": symbol, "raw": data}

    def set_leverage_and_margin(
        self, symbol: str, leverage: int, margin_mode: Literal["isolated", "cross"]
    ) -> None:
        bit_sym = to_bitunix_symbol(symbol)
        # https://www.bitunix.com/api-docs/futures/account/change_margin_mode.html
        mode = "ISOLATION" if margin_mode == "isolated" else "CROSS"
        self._request(
            "POST",
            PATH_CHANGE_MARGIN_MODE,
            body={
                "marginMode": mode,
                "symbol": bit_sym,
                "marginCoin": self.margin_coin,
            },
            auth=True,
        )
        # https://www.bitunix.com/api-docs/futures/account/change_leverage.html
        self._request(
            "POST",
            PATH_CHANGE_LEVERAGE,
            body={
                "symbol": bit_sym,
                "leverage": int(leverage),
                "marginCoin": self.margin_coin,
            },
            auth=True,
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
        # https://www.bitunix.com/api-docs/futures/tp_sl/place_tp_sl_order.html
        # Requires positionId — fetch open position first.
        _ = (side, client_order_id, reduce_only)
        pos = self.fetch_position(symbol)
        if pos is None or not pos.get("positionId"):
            raise CapabilityError(
                "Bitunix futures TP/SL requires an open position with positionId"
            )
        body: dict[str, Any] = {
            "symbol": to_bitunix_symbol(symbol),
            "positionId": str(pos["positionId"]),
            "slPrice": str(stop_price),
            "slStopType": "MARK_PRICE",
            "slOrderType": "MARKET",
            "slQty": str(amount),
        }
        data = self._request("POST", PATH_PLACE_TPSL, body=body, auth=True)
        if not isinstance(data, dict):
            raise ExchangeError("Unexpected tpsl place_order response")
        return {
            "id": str(data.get("orderId")),
            "symbol": symbol,
            "type": "stop",
            "stopPrice": stop_price,
            "amount": amount,
            "status": "open",
            "raw": data,
        }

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
        _ = (side, client_order_id, reduce_only)
        pos = self.fetch_position(symbol)
        if pos is None or not pos.get("positionId"):
            raise CapabilityError(
                "Bitunix futures TP/SL requires an open position with positionId"
            )
        body: dict[str, Any] = {
            "symbol": to_bitunix_symbol(symbol),
            "positionId": str(pos["positionId"]),
            "tpPrice": str(tp_price),
            "tpStopType": "MARK_PRICE",
            "tpOrderType": "MARKET",
            "tpQty": str(amount),
        }
        data = self._request("POST", PATH_PLACE_TPSL, body=body, auth=True)
        if not isinstance(data, dict):
            raise ExchangeError("Unexpected tpsl place_order response")
        return {
            "id": str(data.get("orderId")),
            "symbol": symbol,
            "type": "take_profit",
            "price": tp_price,
            "amount": amount,
            "status": "open",
            "raw": data,
        }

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
        info = (
            self._markets.get(symbol)
            or self._markets.get(to_bitunix_symbol(symbol))
            or self._markets.get(symbol.replace(":USDT", ""))
        )
        if info is None:
            raise ExchangeError(f"Unknown Bitunix futures market: {symbol}")
        return info

    @staticmethod
    def _orders_from_pending(data: Any) -> list[dict[str, Any]]:
        if data is None:
            return []
        if isinstance(data, list):
            return [r for r in data if isinstance(r, dict)]
        if isinstance(data, dict):
            order_list = data.get("orderList")
            if isinstance(order_list, list):
                return [r for r in order_list if isinstance(r, dict)]
            return [data]
        return []

    def _normalize_order(
        self, raw: dict[str, Any], *, fallback_symbol: str | None
    ) -> dict[str, Any]:
        status_map = {
            "INIT": "open",
            "NEW": "open",
            "PART_FILLED": "open",
            "FILLED": "closed",
            "CANCELED": "canceled",
        }
        status_raw = str(raw.get("status") or "").upper()
        side_raw = str(raw.get("side") or "").upper()
        side: OrderSide = "buy" if side_raw == "BUY" else "sell"
        symbol = fallback_symbol or from_bitunix_symbol(str(raw.get("symbol") or ""))
        if symbol and ":" not in symbol and "/" in symbol:
            base, quote = symbol.split("/", 1)
            symbol = f"{base}/{quote}:{quote}"
        try:
            amount = float(raw.get("qty") or 0)
        except (TypeError, ValueError):
            amount = 0.0
        try:
            filled = float(raw.get("tradeQty") or 0)
        except (TypeError, ValueError):
            filled = 0.0
        try:
            price = float(raw.get("price") or 0) or None
        except (TypeError, ValueError):
            price = None
        order_type = str(raw.get("orderType") or raw.get("type") or "LIMIT").lower()
        return {
            "id": str(raw.get("orderId")),
            "clientOrderId": raw.get("clientId"),
            "symbol": symbol,
            "side": side,
            "type": "market" if order_type == "market" else "limit",
            "amount": amount,
            "price": price,
            "filled": filled,
            "remaining": max(0.0, amount - filled),
            "status": status_map.get(status_raw, "open"),
            "reduceOnly": bool(raw.get("reduceOnly")),
            "raw": raw,
        }
