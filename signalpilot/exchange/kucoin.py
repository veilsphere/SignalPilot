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
import math
import time
import uuid
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

import httpx

from signalpilot.exchange.adapter import (
    CapabilityError,
    ExchangeError,
    MarketInfo,
    OrderSide,
    OrderType,
    PrecisionResult,
)
from signalpilot.exchange.kucoin_capabilities import (
    KuCoinAccountMode,
    KuCoinPositionMode,
    KuCoinRuntimeCaps,
)
from signalpilot.exchange.kucoin_rate import KuCoinRateLimiter
from signalpilot.exchange.precision import (
    format_increment,
    increment_decimals,
    increment_from_raw,
    snap_amount_for_market,
    snap_price_for_market,
    snap_to_increment,
)
from signalpilot.exchange.venue_error import (
    build_exchange_error,
    parse_api_error,
    parse_http_error,
    should_retry_order_lookup,
)

logger = logging.getLogger(__name__)

KUCOIN_SPOT_URL = "https://api.kucoin.com"
KUCOIN_SANDBOX_URL = "https://openapi-sandbox.kucoin.com"
KUCOIN_FUTURES_URL = "https://api-futures.kucoin.com"

UNSUPPORTED = "UNSUPPORTED"

# KuCoin USDT-M BTC perpetual is listed as XBTUSDTM; unify display as BTC/USDT.
_FUTURES_VENUE_BASE: dict[str, str] = {"BTC": "XBT"}
_FUTURES_DISPLAY_BASE: dict[str, str] = {"XBT": "BTC"}

_ORDER_FETCH_DELAYS_S = (0.0, 0.5)
_ACCOUNT_CACHE_TTL_S = 3.0

_FUTURES_CREATE_ORDER_PARAM_KEYS = frozenset({"marginMode"})


def _format_usdt_transfer_amount(amount: float) -> str:
    try:
        dec = Decimal(str(amount))
    except (InvalidOperation, ValueError) as exc:
        raise ExchangeError("invalid_transfer_amount") from exc
    if not dec.is_finite() or dec <= 0:
        raise ExchangeError("invalid_transfer_amount")
    quantized = dec.quantize(Decimal("0.00000001"))
    return format(quantized, "f")


def _benign_stop_cancel_error(exc: BaseException) -> bool:
    """True only when the venue says the stop is already gone or not cancelable."""
    from signalpilot.exchange.venue_error import parse_from_exception

    info = parse_from_exception(exc)
    text = str(exc).lower()
    code = str(info.official_code or "").strip()
    msg = str(info.message or "").strip().lower()
    if code == "404" or info.http_status == 404:
        if msg in ("not found", "") or (not msg and "not found" in text and "order" not in text):
            return False
    if code == "100004" or "100004" in text or "not cancelable" in text:
        return True
    for token in (
        "order does not exist",
        "order not exist",
        "ordernotexist",
        "already canceled",
        "already cancelled",
        "already filled",
    ):
        if token in text or token in msg:
            return True
    return False


def _margin_mode_api(value: Any) -> Literal["CROSS", "ISOLATED"]:
    text = str(value).strip().upper()
    if text == "CROSS":
        return "CROSS"
    if text == "ISOLATED":
        return "ISOLATED"
    raise ExchangeError(f"unsupported marginMode: {value!r}")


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
        venue_base = _FUTURES_VENUE_BASE.get(base, base)
        return f"{venue_base}{quote}M" if quote == "USDT" else f"{venue_base}{quote}"
    return base_quote.replace("/", "-")


def _unify_kucoin_symbol(venue_symbol: str | None, *, futures: bool) -> str | None:
    if not venue_symbol:
        return None
    text = str(venue_symbol).strip().upper()
    if text.endswith("USDTM") or (futures and "USDTM" in text):
        base = text[: -len("USDTM")] if text.endswith("USDTM") else text.replace("USDTM", "")
        base = _FUTURES_DISPLAY_BASE.get(base, base)
        return f"{base}/USDT"
    if futures:
        if "-" in text:
            base, quote = text.split("-", 1)
            return f"{_FUTURES_DISPLAY_BASE.get(base, base)}/{quote}"
    if "/" in text:
        return text
    if "-" in text:
        return text.replace("-", "/")
    return text


def _price_or_avg_missing(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str) and value.strip() in ("", "0"):
        return True
    try:
        return float(value) == 0.0
    except (TypeError, ValueError):
        return False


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
        default_leverage: int = 1,
        default_margin_mode: Literal["isolated", "cross"] = "isolated",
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
        self._contract_meta: dict[str, dict[str, Any]] = {}
        self._rate = KuCoinRateLimiter()
        self.caps = KuCoinRuntimeCaps(private_ws=False)
        self._client = httpx.Client(
            base_url=self.base_url,
            timeout=timeout_seconds,
            transport=transport,
        )
        self._default_leverage = max(1, int(default_leverage))
        if default_margin_mode not in ("isolated", "cross"):
            raise ExchangeError(f"unsupported margin_mode: {default_margin_mode!r}")
        self._default_margin_mode: Literal["isolated", "cross"] = default_margin_mode
        # Per-symbol leverage/margin after a lazy set_leverage_and_margin call.
        self._symbol_leverage: dict[str, tuple[int, Literal["isolated", "cross"]]] = {}
        self.order_fetch_delays_s = _ORDER_FETCH_DELAYS_S
        self.stop_cancel_verify_sleeps_s: tuple[float, ...] = (0.15, 0.15, 0.15)
        self._event_hook: Any | None = None
        self._account_cache: dict[str, tuple[float, Any]] = {}

    def connect(self) -> None:
        if not self.api_key or not self.api_secret:
            raise ExchangeError("KuCoin requires API key and secret")
        if not self.passphrase:
            raise ExchangeError("KuCoin requires API passphrase (SIGNALPILOT_EXCHANGE_PASSPHRASE)")
        if self.market_type == "usdt_swap":
            if not self.caps.reduce_only:
                raise CapabilityError(f"{UNSUPPORTED}:reduce_only_unverified for kucoin usdt_swap")
            self.verify_futures_trading_guards()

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

    def set_event_hook(self, hook: Any | None) -> None:
        """Optional callback for REST errors (installed by ExecutionManager)."""
        self._event_hook = hook

    def _emit_error_event(
        self,
        method: str,
        path: str,
        info: Any,
        *,
        operator_visible: bool | None = None,
    ) -> None:
        hook = self._event_hook
        if not callable(hook):
            return
        if operator_visible is None:
            operator_visible = not (
                info.http_status == 404 and method.upper() == "GET" and "orders" in path
            )
        try:
            hook(
                method=method,
                path=path,
                venue_code=info.official_code,
                venue_message=info.message,
                request_id=info.request_id,
                http_status=info.http_status,
                detail=info.safe_text,
                is_rate_limited=info.is_rate_limited,
                operator_visible=operator_visible,
            )
        except Exception:
            logger.debug("kucoin event hook failed", exc_info=True)

    def _auth_headers(self, method: str, endpoint: str, body_s: str) -> dict[str, str]:
        """Build KuCoin v2 signed headers for one attempt (fresh timestamp)."""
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
        headers = {
            "Content-Type": "application/json",
            "KC-API-KEY": self.api_key,
            "KC-API-SIGN": sign,
            "KC-API-TIMESTAMP": ts,
            "KC-API-KEY-VERSION": "2",
        }
        if self.passphrase:
            headers["KC-API-PASSPHRASE"] = kucoin_passphrase(self.api_secret, self.passphrase)
        return headers

    def _request_id_from_response(
        self, resp: httpx.Response, payload: Any | None = None
    ) -> str | None:
        from signalpilot.exchange.venue_error import request_id_from_body, request_id_from_headers

        rid = request_id_from_headers(resp.headers)
        if rid:
            return rid
        if isinstance(payload, dict):
            return request_id_from_body(payload) or (
                request_id_from_body(payload.get("data"))
                if isinstance(payload.get("data"), dict)
                else None
            )
        return None

    def _request_with_retries(
        self,
        method: str,
        path: str,
        *,
        private: bool,
        pool: str,
        send: Any,
        rate_limit_retries: int = 0,
    ) -> Any:
        resp = send()
        if resp.status_code >= 400:
            info = parse_http_error(resp.status_code, resp.text or "", headers=resp.headers)
            if private:
                self._emit_error_event(method, path, info)
            if info.is_rate_limited and not private:
                # No retry for public data, but back off the whole public pool.
                wait = info.retry_after if info.retry_after is not None else 5.0
                self._rate.pause("public", min(max(float(wait), 1.0), 60.0))
            if info.is_rate_limited and private and rate_limit_retries < 2:
                wait = info.retry_after if info.retry_after is not None else 2.0
                wait = min(max(float(wait), 0.5), 30.0)
                self._rate.pause(pool, wait)
                time.sleep(wait)
                return self._request_with_retries(
                    method,
                    path,
                    private=private,
                    pool=pool,
                    send=send,
                    rate_limit_retries=rate_limit_retries + 1,
                )
            raise build_exchange_error(info)
        try:
            payload = resp.json()
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict) and payload.get("code") not in ("200000", 200000, None):
            req_id = self._request_id_from_response(resp, payload)
            info = parse_api_error(payload.get("code"), payload.get("msg"), request_id=req_id)
            if private:
                self._emit_error_event(method, path, info)
            if info.is_rate_limited and private and rate_limit_retries < 2:
                wait = 2.0
                self._rate.pause(pool, wait)
                time.sleep(wait)
                return self._request_with_retries(
                    method,
                    path,
                    private=private,
                    pool=pool,
                    send=send,
                    rate_limit_retries=rate_limit_retries + 1,
                )
            raise build_exchange_error(info)
        return payload.get("data") if isinstance(payload, dict) else payload

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        private: bool = True,
        _rate_limit_retries: int = 0,
    ) -> Any:
        query = ""
        if params:
            parts = [f"{k}={v}" for k, v in sorted(params.items()) if v is not None]
            query = "?" + "&".join(parts) if parts else ""
        endpoint = path + query
        body_s = json.dumps(body) if body is not None else ""
        pool = "futures" if self.market_type == "usdt_swap" else "spot"

        def _send() -> httpx.Response:
            if private:
                self._rate.acquire(pool)
                headers = self._auth_headers(method, endpoint, body_s)
            else:
                # Public calls share the server IP with the trader: pace them too.
                self._rate.acquire("public")
                headers = {"Content-Type": "application/json"}
            return self._client.request(method, endpoint, content=body_s or None, headers=headers)

        return self._request_with_retries(
            method,
            path,
            private=private,
            pool=pool,
            send=_send,
            rate_limit_retries=_rate_limit_retries,
        )

    def _spot_private_request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
    ) -> Any:
        """Authenticated request against the spot API host (e.g. Flex Transfer)."""
        body_s = json.dumps(body) if body is not None else ""
        endpoint = path
        spot_base = KUCOIN_SANDBOX_URL if self.mode == "testnet" else KUCOIN_SPOT_URL

        def _send() -> httpx.Response:
            self._rate.acquire("spot")
            headers = self._auth_headers(method, endpoint, body_s)
            with httpx.Client(base_url=spot_base, timeout=30.0) as client:
                return client.request(method, endpoint, content=body_s or None, headers=headers)

        return self._request_with_retries(
            method,
            path,
            private=True,
            pool="spot",
            send=_send,
            rate_limit_retries=0,
        )

    def _futures_multiplier(self, symbol: str) -> float:
        meta = self._contract_meta.get(symbol)
        if meta is None:
            self.load_markets()
            meta = self._contract_meta.get(symbol)
        if not meta or meta.get("multiplier") is None:
            raise ExchangeError("missing_contract_multiplier")
        mult = float(meta["multiplier"])
        if not math.isfinite(mult) or mult <= 0:
            raise ExchangeError("invalid_contract_multiplier")
        return abs(mult)

    def _lots_to_base(self, symbol: str, lots: float) -> float:
        return lots * self._futures_multiplier(symbol)

    def _base_to_lots_payload(self, symbol: str, base_amount: float) -> str:
        """Snap size in base coins, convert to integer lot count for the futures API."""
        size_s = self._size_payload(symbol, base_amount)
        base_snapped = float(size_s)
        mult = self._futures_multiplier(symbol)
        meta = self._contract_meta.get(symbol) or {}
        lot = float(meta.get("lotSize") or 1)
        lot_inc = increment_from_raw(
            str(int(lot)) if lot == int(lot) else str(lot)
        ) or increment_from_raw("1")
        assert lot_inc is not None
        lots_raw = base_snapped / mult
        lots_snapped = snap_to_increment(lots_raw, lot_inc, mode="floor")
        if lots_snapped is None or float(lots_snapped) <= 0:
            raise ExchangeError("below_min_amount")
        lots_f = float(lots_snapped)
        if lots_f == int(lots_f):
            return str(int(lots_f))
        return format_increment(lots_snapped, lot_inc)

    def get_position_mode(self) -> KuCoinPositionMode:
        if self.market_type != "usdt_swap":
            raise CapabilityError(f"{UNSUPPORTED}:position_mode_on_spot")
        data = self._request("GET", "/api/v2/position/getPositionMode") or {}
        raw = data.get("positionMode")
        if raw is None:
            raise ExchangeError("unverified_position_mode")
        text = str(raw).strip()
        if text == "0":
            return KuCoinPositionMode.one_way
        if text == "1":
            return KuCoinPositionMode.hedge
        raise ExchangeError(f"unexpected positionMode: {raw!r}")

    def verify_futures_trading_guards(self) -> None:
        mode = self.get_position_mode()
        if mode != KuCoinPositionMode.one_way:
            raise CapabilityError(f"{UNSUPPORTED}:hedge_position_mode")
        self.caps = KuCoinRuntimeCaps(
            account_mode=self.caps.account_mode,
            position_mode=KuCoinPositionMode.one_way,
            margin_mode=self.caps.margin_mode,
            contract_multiplier=self.caps.contract_multiplier,
            private_ws=self.caps.private_ws,
            reduce_only=self.caps.reduce_only,
        )

    def flex_transfer_trade_to_contract(
        self, amount: float, *, client_order_id: str | None = None
    ) -> dict[str, Any]:
        """Spot-host Flex Transfer TRADE→CONTRACT (operator-only; not used by the trading loop)."""
        if self.market_type != "usdt_swap":
            raise CapabilityError(f"{UNSUPPORTED}:flex_transfer_requires_futures_config")
        if not math.isfinite(amount) or amount <= 0:
            raise ExchangeError("invalid_transfer_amount")
        cid = client_order_id or uuid.uuid4().hex[:24]
        body = {
            "clientOid": cid,
            "type": "INTERNAL",
            "currency": "USDT",
            "fromAccountType": "TRADE",
            "toAccountType": "CONTRACT",
            "amount": _format_usdt_transfer_amount(amount),
        }
        data = self._spot_private_request("POST", "/api/v3/accounts/universal-transfer", body=body)
        return {"clientOid": cid, "data": data}

    _SCALED_CONTRACT_PREFIXES: tuple[int, ...] = (1_000_000, 10_000, 1_000)

    def _scaled_only_contract(self, symbol: str) -> tuple[str, float] | None:
        if self.market_type != "usdt_swap":
            return None
        text = symbol.strip().upper()
        if "/" not in text:
            return None
        markets = self.load_markets()
        if text in markets:
            return None
        base, quote = text.split("/", 1)
        if base and base[0].isdigit():
            return None
        for prefix in self._SCALED_CONTRACT_PREFIXES:
            scaled = f"{prefix}{base}/{quote}"
            if scaled in markets:
                return scaled, float(prefix)
        return None

    def scaled_contract_for(self, symbol: str) -> tuple[str, float] | None:
        """Map signal symbol to venue scaled contract when only e.g. 1000BASE exists."""
        return self._scaled_only_contract(symbol)

    def scaled_contract_skip_reason(self, symbol: str) -> str | None:
        """Permanent skip when only a scaled contract exists and translation is disabled."""
        mapped = self._scaled_only_contract(symbol)
        if mapped is None:
            return None
        scaled_sym, _factor = mapped
        meta = self._contract_meta.get(scaled_sym) or {}
        venue_sym = str(meta.get("venue_symbol") or kucoin_symbol(scaled_sym, futures=True))
        return f"unsupported_scaled_contract:{venue_sym}"

    def load_markets(self) -> dict[str, MarketInfo]:
        if self._markets:
            return dict(self._markets)
        if self.market_type == "spot":
            data = self._request("GET", "/api/v2/symbols", private=False) or []
            for item in data:
                if not item.get("enableTrading"):
                    continue
                sym = f"{item['baseCurrency']}/{item['quoteCurrency']}"
                base_inc = increment_from_raw(item.get("baseIncrement"))
                price_inc = increment_from_raw(item.get("priceIncrement"))
                # quoteIncrement is a quote-currency step, never a base size or price tick.
                _ = item.get("quoteIncrement")
                self._markets[sym] = MarketInfo(
                    symbol=sym,
                    base=item["baseCurrency"],
                    quote=item["quoteCurrency"],
                    amount_precision=increment_decimals(base_inc) if base_inc is not None else None,
                    price_precision=increment_decimals(price_inc)
                    if price_inc is not None
                    else None,
                    amount_step=float(base_inc) if base_inc is not None else None,
                    price_step=float(price_inc) if price_inc is not None else None,
                    amount_increment=format_increment(base_inc, base_inc)
                    if base_inc is not None
                    else None,
                    price_increment=format_increment(price_inc, price_inc)
                    if price_inc is not None
                    else None,
                    min_amount=float(item.get("baseMinSize") or 0),
                    min_cost=float(item.get("quoteMinSize") or 0),
                    active=True,
                )
        else:
            data = self._request("GET", "/api/v1/contracts/active", private=False) or []
            for item in data:
                sym = str(item.get("symbol", ""))
                if not sym:
                    continue
                mult_raw = item.get("multiplier")
                if mult_raw is None:
                    logger.warning("kucoin contract %s missing multiplier — skipped", sym)
                    continue
                venue_base = sym.replace("USDTM", "") if sym.endswith("USDTM") else sym
                display_base = _FUTURES_DISPLAY_BASE.get(venue_base, venue_base)
                lot_inc = increment_from_raw(item.get("lotSize")) or increment_from_raw("1")
                assert lot_inc is not None
                tick_inc = increment_from_raw(item.get("tickSize"))
                lot = float(lot_inc)
                tick = float(tick_inc) if tick_inc is not None else None
                mult = float(mult_raw)
                base_step = (lot * abs(mult)) if mult is not None and mult > 0 else None
                base_inc = (
                    increment_from_raw(format(base_step, "f")) if base_step is not None else None
                )
                meta: dict[str, Any] = {
                    "venue_symbol": sym,
                    "lotSize": lot,
                    "tickSize": tick,
                }
                if mult is not None:
                    meta["multiplier"] = mult
                for unified in {f"{display_base}/USDT", f"{venue_base}/USDT"}:
                    self._contract_meta[unified] = meta
                    self._markets[unified] = MarketInfo(
                        symbol=unified,
                        base=display_base,
                        quote="USDT",
                        min_amount=base_step if base_step is not None else lot,
                        amount_step=base_step,
                        price_step=tick,
                        amount_increment=(
                            format_increment(base_inc, base_inc)
                            if base_inc is not None
                            else format_increment(lot_inc, lot_inc)
                        ),
                        price_increment=(
                            format_increment(tick_inc, tick_inc) if tick_inc is not None else None
                        ),
                        active=bool(item.get("status") == "Open"),
                        contract_multiplier=mult,
                    )
        return dict(self._markets)

    def min_order_notional(self, symbol: str, *, mark_price: float) -> float:
        """Minimum notional for one lot: lotSize * |multiplier| * mark."""
        if self.market_type != "usdt_swap":
            markets = self.load_markets()
            info = markets.get(symbol)
            if info is None:
                return 0.0
            return max(info.min_cost, info.min_amount * mark_price)
        meta = self._contract_meta.get(symbol)
        if meta is None:
            self.load_markets()
            meta = self._contract_meta.get(symbol)
        if not meta:
            return 0.0
        lot = float(meta.get("lotSize") or 1)
        if meta.get("multiplier") is None:
            return 0.0
        mult = abs(float(meta["multiplier"]))
        if not math.isfinite(mult) or mult <= 0:
            return 0.0
        return lot * mult * mark_price

    def _cached_private(self, cache_key: str, fetch: Any) -> Any:
        now = time.monotonic()
        hit = self._account_cache.get(cache_key)
        if hit is not None and now - hit[0] < _ACCOUNT_CACHE_TTL_S:
            return hit[1]
        data = fetch()
        self._account_cache[cache_key] = (now, data)
        return data

    def _spot_trade_accounts(self) -> list[dict[str, Any]]:
        cache_key = "spot:trade_accounts"
        data = self._cached_private(
            cache_key,
            lambda: self._request("GET", "/api/v1/accounts", params={"type": "trade"}) or [],
        )
        return data if isinstance(data, list) else []

    def _futures_account_overview(self, quote: str) -> dict[str, Any]:
        cache_key = f"futures:overview:{quote.upper()}"
        data = self._cached_private(
            cache_key,
            lambda: (
                self._request("GET", "/api/v1/account-overview", params={"currency": quote}) or {}
            ),
        )
        return data if isinstance(data, dict) else {}

    def fetch_balance_quote(self, quote: str = "USDT") -> float:
        if self.market_type == "spot":
            for acc in self._spot_trade_accounts():
                if str(acc.get("currency")).upper() == quote.upper():
                    return float(acc.get("available") or 0)
            return 0.0
        data = self._futures_account_overview(quote)
        # Risk/drawdown equity is accountEquity (includes isolated margin and UPNL).
        # availableBalance shrinks as margin is locked and must not be treated as equity.
        if data.get("accountEquity") is None:
            raise ExchangeError("futures accountEquity missing")
        return float(data["accountEquity"])

    def fetch_available_quote(self, quote: str = "USDT") -> float:
        """Isolated/transferable available funds (not total equity)."""
        if self.market_type == "spot":
            return self.fetch_balance_quote(quote)
        data = self._futures_account_overview(quote)
        if data.get("availableBalance") is None:
            raise ExchangeError("futures availableBalance missing")
        return float(data["availableBalance"])

    def fetch_ticker(self, symbol: str) -> dict[str, Any]:
        ks = kucoin_symbol(symbol, futures=self.market_type == "usdt_swap")
        if self.market_type == "spot":
            data = self._request("GET", "/api/v1/market/orderbook/level1", params={"symbol": ks})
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
        lots = float(data.get("currentQty") or 0)
        if lots == 0:
            return None
        qty = self._lots_to_base(symbol, abs(lots)) * (1 if lots > 0 else -1)
        return {"symbol": symbol, "contracts": qty, "side": "long" if lots > 0 else "short"}

    def _market_info(self, symbol: str) -> MarketInfo | None:
        markets = self.load_markets()
        return markets.get(symbol)

    def _size_payload(self, symbol: str, amount: float) -> str:
        info = self._market_info(symbol)
        snapped = snap_amount_for_market(amount, info)
        if not snapped.ok or snapped.amount is None:
            raise ExchangeError(snapped.reject_reason or "below_min_amount")
        inc = (
            increment_from_raw(
                getattr(info, "amount_increment", None) or getattr(info, "amount_step", None)
            )
            if info
            else None
        )
        if inc is None:
            return format(snapped.amount, "f")
        exact = snap_to_increment(snapped.amount, inc, mode="floor")
        return format_increment(exact, inc) if exact is not None else format(snapped.amount, "f")

    def _price_payload(
        self,
        symbol: str,
        price: float,
        *,
        side: str,
        kind: str,
        position_side: str | None = None,
    ) -> str:
        from signalpilot.exchange.precision import price_snap_mode

        info = self._market_info(symbol)
        if position_side is None:
            position_side = "long" if side == "buy" else "short"
        inc = None
        if info is not None:
            inc = increment_from_raw(info.price_increment or info.price_step)
        mode = price_snap_mode(position_side, kind)  # type: ignore[arg-type]
        if inc is None:
            snapped = snap_price_for_market(price, info, side=position_side, kind=kind)  # type: ignore[arg-type]
            if not snapped.ok or snapped.price is None:
                raise ExchangeError(snapped.reject_reason or "invalid_price")
            return format(snapped.price, "f")
        exact = snap_to_increment(price, inc, mode=mode)
        if exact is None:
            raise ExchangeError("invalid_price")
        return format_increment(exact, inc)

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
        ks = kucoin_symbol(symbol, futures=self.market_type == "usdt_swap")
        cid = client_order_id or uuid.uuid4().hex[:24]
        size_s = self._size_payload(symbol, amount)
        if self.market_type == "spot":
            body: dict[str, Any] = {
                "clientOid": cid,
                "side": side,
                "symbol": ks,
                "type": order_type,
                "size": size_s,
            }
            if price is not None and order_type == "limit":
                body["price"] = self._price_payload(symbol, price, side=side, kind="limit_entry")
            data = self._request("POST", "/api/v1/orders", body=body)
            oid = (data or {}).get("orderId") if isinstance(data, dict) else data
            return self._create_order_result(oid, symbol=symbol, client_order_id=cid)
        _ = size_s
        if reduce_only and not self.caps.reduce_only:
            raise CapabilityError(f"{UNSUPPORTED}:reduce_only")
        lots_s = self._base_to_lots_payload(symbol, amount)
        from decimal import Decimal as _Dec

        size_num = _Dec(lots_s)
        margin_mode = self._configured_margin_mode(symbol, params)
        body = {
            "clientOid": cid,
            "side": side,
            "symbol": ks,
            "type": order_type,
            "size": int(size_num) if size_num == size_num.to_integral_value() else lots_s,
            "leverage": self._configured_leverage(symbol),
            "marginMode": margin_mode,
            "positionSide": "BOTH",
            "reduceOnly": reduce_only,
        }
        if price is not None and order_type == "limit":
            body["price"] = self._price_payload(symbol, price, side=side, kind="limit_entry")
        if params:
            for key in _FUTURES_CREATE_ORDER_PARAM_KEYS:
                if key not in params:
                    continue
                if key == "marginMode":
                    body["marginMode"] = _margin_mode_api(params[key])
        data = self._request("POST", "/api/v1/orders", body=body)
        oid = (data or {}).get("orderId") if isinstance(data, dict) else data
        return self._create_order_result(oid, symbol=symbol, client_order_id=cid)

    def _create_order_result(
        self, order_id: Any, *, symbol: str, client_order_id: str
    ) -> dict[str, Any]:
        oid = str(order_id) if order_id is not None else ""
        detail = self._fetch_order_by_id_with_retry(oid) if oid else None
        if detail:
            detail.setdefault("clientOrderId", client_order_id)
            detail.setdefault("id", oid)
            return detail
        return {
            "id": oid,
            "clientOrderId": client_order_id,
            "symbol": symbol,
            "status": "open",
            "filled": 0.0,
            "average": None,
        }

    def _fetch_order_by_id_with_retry(self, order_id: str) -> dict[str, Any] | None:
        for delay in self.order_fetch_delays_s:
            if delay:
                time.sleep(delay)
            try:
                raw = self._request("GET", f"/api/v1/orders/{order_id}")
            except ExchangeError as exc:
                if should_retry_order_lookup(exc):
                    continue
                return None
            if raw:
                return self._normalize_order(raw)
        return None

    def _fetch_raw_by_client_oid(
        self, client_order_id: str, *, symbol: str | None = None
    ) -> dict[str, Any] | None:
        try:
            if self.market_type == "spot":
                return self._request("GET", f"/api/v1/order/client-order/{client_order_id}")
        except ExchangeError:
            if self.market_type == "spot":
                try:
                    return self._request(
                        "GET",
                        "/api/v1/order/byClientOid",
                        params={"clientOid": client_order_id},
                    )
                except ExchangeError:
                    return None
            return None
        if self.market_type == "usdt_swap":
            ks = kucoin_symbol(symbol, futures=True) if symbol else None
            params: dict[str, Any] = {"clientOid": client_order_id}
            if ks:
                params["symbol"] = ks
            try:
                return self._request("GET", "/api/v1/orders/byClientOid", params=params)
            except ExchangeError:
                return None
        return None

    def fetch_order(
        self, order_id: str, symbol: str | None = None, *, client_order_id: str | None = None
    ) -> dict[str, Any] | None:
        if not order_id and not client_order_id:
            return None
        if client_order_id:
            for delay in self.order_fetch_delays_s:
                if delay:
                    time.sleep(delay)
                raw = self._fetch_raw_by_client_oid(client_order_id, symbol=symbol)
                if raw:
                    return self._normalize_order(raw)
        if order_id:
            # (Previously followed by a third identical GET; dropped to save rate budget.)
            return self._fetch_order_by_id_with_retry(str(order_id))
        return None

    def _fetch_open_stop_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        if self.market_type == "spot":
            params: dict[str, Any] = {}
            if symbol:
                params["symbol"] = kucoin_symbol(symbol, futures=False)
            data = self._request("GET", "/api/v1/stop-order", params=params) or {}
            items = data.get("items") if isinstance(data, dict) else data
            return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []
        out: list[dict[str, Any]] = []
        page = 1
        while page < 50:
            params = {"currentPage": page, "pageSize": 50}
            if symbol:
                params["symbol"] = kucoin_symbol(symbol, futures=True)
            data = self._request("GET", "/api/v1/stopOrders", params=params) or {}
            if not isinstance(data, dict):
                break
            items = data.get("items")
            if not isinstance(items, list) or not items:
                break
            out.extend(x for x in items if isinstance(x, dict))
            total_pages = int(data.get("totalPage") or 1)
            if page >= total_pages:
                break
            page += 1
        return out

    def fetch_open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"status": "active"}
        if symbol and self.market_type == "spot":
            params["symbol"] = kucoin_symbol(symbol, futures=False)
        data = self._request("GET", "/api/v1/orders", params=params) or {}
        items = data.get("items") if isinstance(data, dict) else data
        if not isinstance(items, list):
            items = []
        merged = [self._normalize_order(x) for x in items if x]
        for raw in self._fetch_open_stop_orders(symbol):
            merged.append(self._normalize_order(raw))
        return merged

    def cancel_order(
        self,
        order_id: str,
        symbol: str | None = None,
        *,
        client_order_id: str | None = None,
        stop: bool = False,
    ) -> dict[str, Any]:
        oid = str(order_id or "").strip()
        cid = str(client_order_id or "").strip() or None
        if stop:
            self._cancel_stop_order(oid, symbol, client_order_id=cid)
            return {"id": oid or cid, "status": "cancelled"}
        if cid:
            if self.market_type == "spot":
                self._request("DELETE", f"/api/v1/order/client-order/{cid}")
            else:
                ks = kucoin_symbol(symbol, futures=True) if symbol else None
                params = {"symbol": ks} if ks else None
                self._request(
                    "DELETE",
                    f"/api/v1/orders/client-order/{cid}",
                    params=params,
                )
        elif oid:
            self._request("DELETE", f"/api/v1/orders/{oid}")
        return {"id": oid or cid, "status": "cancelled"}

    def _futures_stop_still_active(
        self, order_id: str, client_order_id: str | None, symbol: str | None
    ) -> bool:
        oid = str(order_id or "").strip()
        cid = str(client_order_id or "").strip() or None
        if cid and symbol:
            remote = self.fetch_order("", symbol, client_order_id=cid)
            if remote:
                st = str(remote.get("status") or "").lower()
                if st in ("open", "active", "new", "created", "untriggered"):
                    return True
        if oid and symbol:
            remote = self.fetch_order(oid, symbol)
            if remote:
                st = str(remote.get("status") or "").lower()
                if st in ("open", "active", "new", "created", "untriggered"):
                    return True
        for raw in self._fetch_open_stop_orders(symbol):
            roid = str(raw.get("id") or raw.get("orderId") or "")
            rcid = str(raw.get("clientOid") or raw.get("clientOrderId") or "")
            if (oid and roid == oid) or (cid and rcid == cid):
                st = str(raw.get("status") or "untriggered").lower()
                if st not in ("done", "cancelled", "canceled", "triggered", "filled", "closed"):
                    return True
        return False

    def _verify_futures_stop_cancelled(
        self, order_id: str, client_order_id: str | None, symbol: str | None
    ) -> None:
        import time

        attempts = max(1, len(self.stop_cancel_verify_sleeps_s) + 1)
        for i in range(attempts):
            if not self._futures_stop_still_active(order_id, client_order_id, symbol):
                return
            if i < attempts - 1:
                delay = (
                    self.stop_cancel_verify_sleeps_s[i]
                    if i < len(self.stop_cancel_verify_sleeps_s)
                    else 0.0
                )
                if delay > 0:
                    time.sleep(delay)
        raise ExchangeError(f"stop still active after cancel oid={order_id} cid={client_order_id}")

    def _cancel_stop_order(
        self,
        order_id: str,
        symbol: str | None,
        *,
        client_order_id: str | None,
    ) -> None:
        """Cancel one untriggered stop/TP on the venue.

        Spot stops use /api/v1/stop-order. Futures untriggered stops cancel via the
        regular orders DELETE endpoints (same as verified live KuCoin behaviour).
        """
        oid = str(order_id or "").strip()
        cid = str(client_order_id or "").strip() or None

        def _try_cancel(fn: Any) -> None:
            try:
                fn()
            except ExchangeError as exc:
                if _benign_stop_cancel_error(exc):
                    logger.debug("stop cancel benign for oid=%s cid=%s: %s", oid, cid, exc)
                    return
                raise

        if self.market_type == "spot":
            if cid:
                params: dict[str, Any] = {"clientOid": cid}
                if symbol:
                    params["symbol"] = kucoin_symbol(symbol, futures=False)
                _try_cancel(
                    lambda: self._request(
                        "DELETE",
                        "/api/v1/stop-order/cancelOrderByClientOid",
                        params=params,
                    )
                )
                return
            if oid:
                _try_cancel(lambda: self._request("DELETE", f"/api/v1/stop-order/{oid}"))
                return
            raise ExchangeError("stop cancel requires order_id or client_order_id")
        if oid:
            _try_cancel(lambda: self._request("DELETE", f"/api/v1/orders/{oid}"))
        elif cid:
            if not symbol:
                raise ExchangeError("futures stop cancel by clientOid requires symbol")
            ks = kucoin_symbol(symbol, futures=True)
            _try_cancel(
                lambda: self._request(
                    "DELETE",
                    f"/api/v1/orders/client-order/{cid}",
                    params={"symbol": ks},
                )
            )
        else:
            raise ExchangeError("stop cancel requires order_id or client_order_id")
        self._verify_futures_stop_cancelled(oid, cid, symbol)

    def get_margin_mode(self, symbol: str) -> Literal["CROSS", "ISOLATED"]:
        if self.market_type == "spot":
            raise CapabilityError("KuCoin spot does not support get_margin_mode")
        ks = kucoin_symbol(symbol, futures=True)
        data = self._request("GET", "/api/v2/position/getMarginMode", params={"symbol": ks}) or {}
        mode = str(data.get("marginMode") or "").upper()
        if mode not in ("CROSS", "ISOLATED"):
            raise ExchangeError(f"unexpected marginMode from KuCoin: {data!r}")
        return "CROSS" if mode == "CROSS" else "ISOLATED"

    def _configured_leverage(self, symbol: str) -> int:
        cached = self._symbol_leverage.get(symbol)
        if cached is not None:
            return cached[0]
        return self._default_leverage

    def _configured_margin_mode(
        self, symbol: str, params: dict[str, Any] | None = None
    ) -> Literal["CROSS", "ISOLATED"]:
        if params is not None and params.get("marginMode") is not None:
            return _margin_mode_api(params.get("marginMode"))
        cached = self._symbol_leverage.get(symbol)
        mode = cached[1] if cached is not None else self._default_margin_mode
        return "ISOLATED" if mode == "isolated" else "CROSS"

    def set_leverage_and_margin(
        self, symbol: str, leverage: int, margin_mode: Literal["isolated", "cross"]
    ) -> None:
        if self.market_type == "spot":
            raise CapabilityError("KuCoin spot does not support set_leverage")
        if margin_mode not in ("isolated", "cross"):
            raise ExchangeError(f"unsupported margin_mode: {margin_mode!r}")
        lev = max(1, int(leverage))
        cached = self._symbol_leverage.get(symbol)
        if cached == (lev, margin_mode):
            return
        ks = kucoin_symbol(symbol, futures=True)
        mode_api = "ISOLATED" if margin_mode == "isolated" else "CROSS"
        # Isolated leverage is set on the order body; only change margin mode here.
        # Cross leverage uses the official user-leverage endpoint. Do this lazily
        # per symbol on the next order, never as a market-wide preload.
        if cached is None or cached[1] != margin_mode:
            self._request(
                "POST",
                "/api/v2/position/changeMarginMode",
                body={"symbol": ks, "marginMode": mode_api},
            )
        if margin_mode == "cross" and (cached is None or cached != (lev, "cross")):
            self._request(
                "POST",
                "/api/v2/changeCrossUserLeverage",
                body={"symbol": ks, "leverage": lev},
            )
        self._symbol_leverage[symbol] = (lev, margin_mode)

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
            return self._spot_stop(
                symbol, side, amount, stop_price, client_order_id, stop_type="loss"
            )
        if not reduce_only:
            raise CapabilityError(f"{UNSUPPORTED}:protective_stop_without_reduce_only")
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
            return self._spot_stop(
                symbol, side, amount, tp_price, client_order_id, stop_type="entry"
            )
        if not reduce_only:
            raise CapabilityError(f"{UNSUPPORTED}:take_profit_without_reduce_only")
        return self._futures_stop(
            symbol, side, amount, tp_price, client_order_id, reduce_only, take_profit=True
        )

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
        kind = "take_profit" if stop_type == "entry" else "stop"
        body = {
            "clientOid": cid,
            "symbol": ks,
            "side": side,
            "stopPrice": self._price_payload(
                symbol,
                price,
                side=side,
                kind=kind,
                position_side="long" if side == "sell" else "short",
            ),
            "type": "market",
            "stop": stop_type,
            "size": self._size_payload(symbol, amount),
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
        kind = "take_profit" if take_profit else "stop"
        if reduce_only and not self.caps.reduce_only:
            raise CapabilityError(f"{UNSUPPORTED}:reduce_only")
        lots_s = self._base_to_lots_payload(symbol, amount)
        from decimal import Decimal as _Dec

        size_num = _Dec(lots_s)
        body: dict[str, Any] = {
            "clientOid": cid,
            "symbol": ks,
            "side": side,
            "type": "market",
            "size": int(size_num) if size_num == size_num.to_integral_value() else lots_s,
            "leverage": self._configured_leverage(symbol),
            "marginMode": self._configured_margin_mode(symbol),
            "positionSide": "BOTH",
            "reduceOnly": True,
            "stopPriceType": "MP",
            "stopPrice": self._price_payload(
                symbol,
                price,
                side=side,
                kind=kind,
                position_side="long" if side == "sell" else "short",
            ),
        }
        if take_profit:
            body["stop"] = "up" if side == "sell" else "down"
        else:
            body["stop"] = "down" if side == "sell" else "up"
        data = self._request("POST", "/api/v1/orders", body=body)
        return {"id": (data or {}).get("orderId"), "clientOrderId": cid, "status": "open"}

    def amount_to_precision(self, symbol: str, amount: float, price: float) -> PrecisionResult:
        _ = price
        info = self._market_info(symbol)
        if info is None:
            return PrecisionResult(ok=False, reject_reason="unknown_symbol")
        return snap_amount_for_market(amount, info)

    def price_to_precision(self, symbol: str, price: float) -> PrecisionResult:
        info = self._market_info(symbol)
        if info is None:
            return PrecisionResult(ok=False, reject_reason="unknown_symbol")
        # Neutral tick snap for generic callers; protective/limit paths use _price_payload.
        snapped = snap_to_increment(
            price,
            info.price_increment or info.price_step or (10 ** -(info.price_precision or 2)),
            mode="nearest",
        )
        if snapped is None:
            return PrecisionResult(ok=False, reject_reason="invalid_price")
        return PrecisionResult(ok=True, price=float(snapped))

    def _normalize_order(self, data: Any) -> dict[str, Any]:
        if not isinstance(data, dict):
            return {}
        futures = self.market_type == "usdt_swap"
        raw_status = data.get("status")
        if raw_status is not None and str(raw_status).strip() != "":
            status = str(raw_status).lower()
        else:
            is_active = data.get("isActive")
            if is_active is True or str(is_active).lower() in ("true", "1"):
                status = "open"
            elif data.get("cancelExist"):
                status = "cancelled"
            else:
                deal = float(data.get("dealSize") or data.get("filledSize") or 0)
                size = float(data.get("size") or 0)
                if is_active is False and deal > 0:
                    status = "closed"
                elif is_active is False and size > 0 and deal >= size:
                    status = "closed"
                elif is_active is False:
                    status = "closed"
                else:
                    status = "open"
        if status in ("active", "open", "true"):
            status = "open"
        elif status in ("done", "match", "filled"):
            status = "closed"
        elif status in ("cancel", "cancelled", "canceled"):
            status = "cancelled"

        deal_lots = float(data.get("dealSize") or data.get("filledSize") or 0)
        deal_size = deal_lots
        sym = _unify_kucoin_symbol(data.get("symbol"), futures=futures)
        if futures and deal_lots > 0 and sym:
            deal_size = self._lots_to_base(sym, deal_lots)
        average: float | None = None
        if deal_size > 0:
            deal_funds = data.get("dealFunds")
            if deal_funds is not None and not _price_or_avg_missing(deal_funds):
                average = float(deal_funds) / deal_size
            if average is None:
                for key in ("dealValue", "filledValue"):
                    val = data.get(key)
                    if not _price_or_avg_missing(val):
                        average = float(val) / deal_size
                        break
            if average is None:
                for key in ("avgDealPrice", "dealPrice"):
                    val = data.get(key)
                    if not _price_or_avg_missing(val):
                        average = float(val)
                        break

        return {
            "id": data.get("id") or data.get("orderId"),
            "clientOrderId": data.get("clientOid"),
            "symbol": sym,
            "status": status,
            "filled": deal_size,
            "average": average,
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
        self.caps = KuCoinRuntimeCaps(
            account_mode=KuCoinAccountMode.classic,
            margin_mode=self.caps.margin_mode,
            position_mode=self.caps.position_mode,
            contract_multiplier=self.caps.contract_multiplier,
            private_ws=self.caps.private_ws,
            reduce_only=self.caps.reduce_only,
        )
        return KuCoinAccountMode.classic

    def set_position_mode(self, *, hedge: bool) -> None:
        if self.market_type != "usdt_swap":
            raise CapabilityError(f"{UNSUPPORTED}:hedge_mode_on_spot")
        target = "1" if hedge else "0"
        try:
            self._request(
                "POST",
                "/api/v2/position/switchPositionMode",
                body={"positionMode": target},
            )
        except ExchangeError as exc:
            raise CapabilityError(f"{UNSUPPORTED}:position_mode_switch") from exc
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
        if self.market_type == "usdt_swap":
            meta = self._contract_meta.get(symbol)
            if meta is None:
                self.load_markets()
                meta = self._contract_meta.get(symbol)
            if meta and meta.get("multiplier") is not None:
                mult = float(meta["multiplier"])
                if math.isfinite(mult) and mult > 0:
                    return abs(mult)
            data = self._request(
                "GET", "/api/v1/contracts/" + kucoin_symbol(symbol, futures=True), private=False
            )
            if isinstance(data, dict) and data.get("multiplier") is not None:
                mult = float(data["multiplier"])
                if math.isfinite(mult) and mult > 0:
                    return abs(mult)
            raise ExchangeError("missing_contract_multiplier")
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
