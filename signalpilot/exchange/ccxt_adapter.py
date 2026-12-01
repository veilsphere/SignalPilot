"""CCXT-backed exchange adapter (enableRateLimit=True)."""

from __future__ import annotations

import logging
import time
from typing import Any, Literal

from signalpilot.exchange.adapter import (
    CapabilityError,
    ExchangeError,
    MarketInfo,
    OrderSide,
    OrderType,
    PrecisionResult,
    SandboxUnsupportedError,
)
from signalpilot.exchange.capabilities import (
    CCXT_VENUES,
    VenueCapabilities,
    get_capabilities,
    sandbox_urls_are_distinct,
)
from signalpilot.risk.sizing import floor_to_step
from signalpilot.secrets import Secrets
from signalpilot.exchange.markets_cache import apply_increments_to_info, extract_from_ccxt_market

logger = logging.getLogger(__name__)


def _import_ccxt() -> Any:
    try:
        import ccxt
    except ImportError as exc:
        raise ExchangeError(
            "ccxt is not installed. Install with: pip install 'signalpilot[exchange]'"
        ) from exc
    return ccxt


class CcxtExchangeAdapter:
    """Long-lived CCXT wrapper with fail-closed capability gates."""

    def __init__(
        self,
        *,
        venue: str,
        mode: Literal["paper", "testnet", "live"],
        secrets: Secrets,
        market_type: Literal["spot", "usdt_swap"] = "spot",
        confirm_no_withdrawal: bool = False,
        default_type_override: str | None = None,
    ) -> None:
        if mode == "paper":
            raise ExchangeError("Use PaperBroker for paper mode")
        venue_l = venue.lower()
        if venue_l not in CCXT_VENUES:
            raise ExchangeError(f"{venue} is not a CCXT venue in this build")
        self.venue = venue_l
        self.mode = mode
        self.secrets = secrets
        self.market_type = market_type
        self.confirm_no_withdrawal = confirm_no_withdrawal
        self.default_type_override = default_type_override
        self.capabilities: VenueCapabilities = get_capabilities(venue_l)
        self._exchange: Any | None = None
        self._markets: dict[str, MarketInfo] = {}

    @property
    def exchange(self) -> Any:
        if self._exchange is None:
            raise ExchangeError("Not connected; call connect() first")
        return self._exchange

    def connect(self) -> None:
        ccxt = _import_ccxt()
        if not hasattr(ccxt, self.venue):
            raise ExchangeError(f"ccxt has no class for venue {self.venue}")
        klass = getattr(ccxt, self.venue)
        options: dict[str, Any] = {"defaultType": "spot" if self.market_type == "spot" else "swap"}
        if self.default_type_override:
            options["defaultType"] = self.default_type_override
        config: dict[str, Any] = {
            "apiKey": self.secrets.exchange_api_key or "",
            "secret": self.secrets.exchange_api_secret or "",
            "enableRateLimit": True,
            "options": options,
        }
        if self.secrets.exchange_passphrase:
            config["password"] = self.secrets.exchange_passphrase
        if self.secrets.exchange_uid:
            config["uid"] = self.secrets.exchange_uid
        ex = klass(config)

        if self.mode == "testnet":
            self._enable_sandbox(ex)

        if self.mode == "live" and not self.confirm_no_withdrawal:
            # Loud checklist when we cannot prove trade-only permissions.
            logger.error(
                "LIVE mode: ensure the API key is TRADE-ONLY (no withdrawal). "
                "Set exchange.i_confirm_no_withdrawal_permission: true after verifying. "
                "Prefer IP whitelist."
            )
            raise ExchangeError(
                "Refusing live trading without exchange.i_confirm_no_withdrawal_permission=true"
            )

        if self.market_type == "usdt_swap" and not self.capabilities.reduce_only:
            raise CapabilityError(
                f"{self.venue} usdt_swap refused: reduce_only not verified; fail closed"
            )
        if self.market_type == "usdt_swap" and not self.capabilities.usdt_swap:
            raise CapabilityError(f"{self.venue} does not support usdt_swap in capability table")

        self._exchange = ex
        self._narrow_capabilities_from_has()

    def _enable_sandbox(self, ex: Any) -> None:
        urls = getattr(ex, "urls", None) or {}
        if not sandbox_urls_are_distinct(urls):
            raise SandboxUnsupportedError(
                f"{self.venue} has no distinct sandbox/test URL set; refusing testnet "
                f"(would risk hitting production)."
            )
        has_sandbox = bool((getattr(ex, "has", {}) or {}).get("sandbox"))
        if not has_sandbox and not self.capabilities.sandbox_supported:
            raise SandboxUnsupportedError(f"{self.venue} sandbox not supported")
        try:
            ex.set_sandbox_mode(True)
        except Exception as exc:
            raise SandboxUnsupportedError(
                f"{self.venue} set_sandbox_mode failed: {exc}"
            ) from exc
        # Re-check after switch — WEEX previously mapped test==prod.
        if not sandbox_urls_are_distinct(getattr(ex, "urls", None) or {}):
            raise SandboxUnsupportedError(
                f"{self.venue} sandbox URLs are not distinct from production after enable"
            )

    def _narrow_capabilities_from_has(self) -> None:
        has = getattr(self.exchange, "has", {}) or {}
        caps = self.capabilities
        # Only narrow, never invent True.
        self.capabilities = VenueCapabilities(
            venue=caps.venue,
            spot=caps.spot,
            usdt_swap=caps.usdt_swap,
            sandbox_supported=caps.sandbox_supported and bool(has.get("sandbox")),
            set_leverage=caps.set_leverage and bool(has.get("setLeverage")),
            set_margin_mode=caps.set_margin_mode and bool(has.get("setMarginMode")),
            set_position_mode=caps.set_position_mode and bool(has.get("setPositionMode")),
            fetch_positions=caps.fetch_positions and bool(has.get("fetchPositions")),
            reduce_only=caps.reduce_only,
            attached_sl_tp=caps.attached_sl_tp
            and bool(has.get("createStopLossOrder") or has.get("createTakeProfitOrder")),
            native_oco_or_bracket=caps.native_oco_or_bracket,
            fetch_api_permissions=caps.fetch_api_permissions,
            client_order_id=caps.client_order_id,
            notes=caps.notes,
        )

    def close(self) -> None:
        if self._exchange is not None:
            try:
                self._exchange.close()
            except Exception:
                pass
            self._exchange = None

    def supports_client_order_id(self) -> bool:
        return self.capabilities.client_order_id

    def load_markets(self) -> dict[str, MarketInfo]:
        raw = self.exchange.load_markets()
        out: dict[str, MarketInfo] = {}
        for symbol, market in raw.items():
            limits = market.get("limits") or {}
            amount_limits = limits.get("amount") or {}
            cost_limits = limits.get("cost") or {}
            precision = market.get("precision") or {}
            amount_step = None
            price_step = None
            # ccxt may expose precision as decimals count or step.
            try:
                if market.get("precision") and precision.get("amount") is not None:
                    p = precision["amount"]
                    amount_step = float(p) if float(p) < 1 else 10 ** (-int(p))
            except Exception:
                amount_step = None
            try:
                if precision.get("price") is not None:
                    p = precision["price"]
                    price_step = float(p) if float(p) < 1 else 10 ** (-int(p))
            except Exception:
                price_step = None
            extracted = extract_from_ccxt_market(market)
            info = MarketInfo(
                symbol=symbol,
                base=str(market.get("base") or ""),
                quote=str(market.get("quote") or ""),
                amount_step=amount_step,
                price_step=price_step,
                amount_increment=extracted.get("amount_increment"),
                price_increment=extracted.get("price_increment"),
                min_amount=float(amount_limits.get("min") or 0.0),
                min_cost=float(cost_limits.get("min") or 0.0),
                active=bool(market.get("active", True)),
            )
            out[symbol] = apply_increments_to_info(info, extracted)
        self._markets = out
        return dict(out)

    def sync_time(self) -> None:
        ex = self.exchange
        if getattr(ex, "has", {}).get("fetchTime"):
            try:
                ex.fetch_time()
            except Exception as exc:
                logger.warning("fetch_time failed for %s: %s", self.venue, exc)
        # Prefer adjustForTimeDifference when supported.
        try:
            if hasattr(ex, "load_time_difference"):
                ex.load_time_difference()
            elif ex.options is not None:
                ex.options["adjustForTimeDifference"] = True
        except Exception as exc:
            logger.warning("time sync adjust failed for %s: %s", self.venue, exc)

    def fetch_balance_quote(self, quote: str = "USDT") -> float:
        bal = self.exchange.fetch_balance()
        total = bal.get("total") or {}
        free = bal.get("free") or {}
        value = total.get(quote)
        if value is None:
            value = free.get(quote)
        try:
            return float(value or 0.0)
        except (TypeError, ValueError) as exc:
            raise ExchangeError(f"Bad balance for {quote}") from exc

    def fetch_position(self, symbol: str) -> dict[str, Any] | None:
        if self.market_type == "spot" or not self.capabilities.fetch_positions:
            return None
        try:
            positions = self.exchange.fetch_positions([symbol])
        except Exception as exc:
            raise ExchangeError(f"fetch_positions failed: {exc}") from exc
        for pos in positions or []:
            size = float(pos.get("contracts") or pos.get("size") or 0)
            if pos.get("symbol") == symbol and abs(size) > 0:
                return dict(pos)
        return None

    def fetch_ticker(self, symbol: str) -> dict[str, Any]:
        return dict(self.exchange.fetch_ticker(symbol))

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
        if reduce_only and not self.capabilities.reduce_only and self.market_type == "usdt_swap":
            raise CapabilityError(f"{self.venue} reduce_only not available")
        order_params: dict[str, Any] = dict(params or {})
        if reduce_only:
            order_params["reduceOnly"] = True
        if client_order_id and self.supports_client_order_id():
            # Common ccxt keys; venues differ — also set clientOrderId.
            order_params.setdefault("newClientOrderId", client_order_id)
            order_params.setdefault("clientOrderId", client_order_id)
            order_params.setdefault("client_oid", client_order_id)

        try:
            result = self.exchange.create_order(
                symbol, order_type, side, amount, price, order_params
            )
            return dict(result)
        except Exception as exc:
            # Timeout / network: reconcile by clientOrderId before bubbling.
            if client_order_id and self.supports_client_order_id() and self._is_uncertain(exc):
                found = self._reconcile_by_client_order_id(symbol, client_order_id)
                if found is not None:
                    logger.warning(
                        "create_order uncertain (%s); reconciled existing clientOrderId=%s",
                        type(exc).__name__,
                        client_order_id,
                    )
                    return found
            raise ExchangeError(f"create_order failed: {exc}") from exc

    def _is_uncertain(self, exc: BaseException) -> bool:
        name = type(exc).__name__.lower()
        text = str(exc).lower()
        return any(
            x in name or x in text
            for x in ("timeout", "network", "timed out", "connection", "requesttimeout")
        )

    def _reconcile_by_client_order_id(
        self, symbol: str, client_order_id: str
    ) -> dict[str, Any] | None:
        # Prefer fetch_order with clientOrderId when supported; else scan open orders.
        try:
            if getattr(self.exchange, "has", {}).get("fetchOrder"):
                order = self.exchange.fetch_order(
                    None, symbol, {"clientOrderId": client_order_id}
                )
                if order:
                    return dict(order)
        except Exception:
            pass
        try:
            for order in self.exchange.fetch_open_orders(symbol) or []:
                cid = order.get("clientOrderId") or (order.get("info") or {}).get("clientOrderId")
                if cid == client_order_id:
                    return dict(order)
        except Exception as exc:
            logger.warning("open-order reconcile failed: %s", exc)
        # Brief pause and one more open-order scan (venue eventual consistency).
        time.sleep(0.2)
        try:
            for order in self.exchange.fetch_open_orders(symbol) or []:
                cid = order.get("clientOrderId") or (order.get("info") or {}).get("clientOrderId")
                if cid == client_order_id:
                    return dict(order)
        except Exception:
            pass
        return None

    def fetch_order(
        self, order_id: str, symbol: str | None = None, *, client_order_id: str | None = None
    ) -> dict[str, Any] | None:
        if client_order_id and symbol:
            return self._reconcile_by_client_order_id(symbol, client_order_id)
        try:
            return dict(self.exchange.fetch_order(order_id, symbol))
        except Exception as exc:
            raise ExchangeError(f"fetch_order failed: {exc}") from exc

    def fetch_open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        try:
            if symbol:
                rows = self.exchange.fetch_open_orders(symbol)
            else:
                rows = self.exchange.fetch_open_orders()
        except Exception as exc:
            raise ExchangeError(f"fetch_open_orders failed: {exc}") from exc
        return [dict(r) for r in rows or []]

    def cancel_order(
        self, order_id: str, symbol: str | None = None, *, client_order_id: str | None = None,
        stop: bool = False,
    ) -> dict[str, Any]:
        _ = stop
        params: dict[str, Any] = {}
        if client_order_id:
            params["clientOrderId"] = client_order_id
        try:
            return dict(self.exchange.cancel_order(order_id, symbol, params))
        except Exception as exc:
            raise ExchangeError(f"cancel_order failed: {exc}") from exc

    def set_leverage_and_margin(
        self, symbol: str, leverage: int, margin_mode: Literal["isolated", "cross"]
    ) -> None:
        if leverage == 1 and not self.capabilities.set_leverage:
            return
        if leverage != 1 and not self.capabilities.set_leverage:
            raise CapabilityError(
                f"{self.venue} cannot set leverage; refuse leverage={leverage} (only 1 allowed)"
            )
        if self.capabilities.set_margin_mode:
            try:
                self.exchange.set_margin_mode(margin_mode, symbol)
            except Exception as exc:
                raise ExchangeError(f"set_margin_mode failed: {exc}") from exc
        if self.capabilities.set_leverage:
            try:
                self.exchange.set_leverage(leverage, symbol)
            except Exception as exc:
                raise ExchangeError(f"set_leverage failed: {exc}") from exc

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
        if self.market_type == "usdt_swap" and reduce_only and not self.capabilities.reduce_only:
            raise CapabilityError("Cannot place unprotected swap stop without reduce_only")
        # Unified ccxt params (venues map these in create_order — do not invent names):
        # - stopLossPrice / stopPrice / triggerPrice (ccxt common)
        # Verified per-venue in ccxt python sources under python/ccxt/<id>.py
        params: dict[str, Any] = {
            "stopPrice": stop_price,
            "triggerPrice": stop_price,
            "reduceOnly": reduce_only,
        }
        if client_order_id:
            params["clientOrderId"] = client_order_id
            params["newClientOrderId"] = client_order_id
        has = getattr(self.exchange, "has", {}) or {}
        try:
            if has.get("createStopLossOrder"):
                return dict(
                    self.exchange.create_order(
                        symbol,
                        "market",
                        side,
                        amount,
                        None,
                        {**params, "stopLossPrice": stop_price},
                    )
                )
            if has.get("createStopOrder"):
                return dict(
                    self.exchange.create_order(symbol, "market", side, amount, None, params)
                )
            # Fallback for venues that implement stop via create_order params only
            # (e.g. Toobit stopPrice, XT stopLoss/triggerPrice).
            if self.capabilities.attached_sl_tp or self.capabilities.reduce_only:
                return dict(
                    self.exchange.create_order(
                        symbol,
                        "market",
                        side,
                        amount,
                        None,
                        {**params, "stopLossPrice": stop_price, "stopLoss": stop_price},
                    )
                )
        except Exception as exc:
            raise ExchangeError(f"place_protective_stop failed: {exc}") from exc
        raise CapabilityError(f"{self.venue} has no stop-loss order helper")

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
        params: dict[str, Any] = {
            "takeProfitPrice": tp_price,
            "takeProfit": tp_price,
            "reduceOnly": reduce_only,
        }
        if client_order_id:
            params["clientOrderId"] = client_order_id
            params["newClientOrderId"] = client_order_id
        has = getattr(self.exchange, "has", {}) or {}
        try:
            if has.get("createTakeProfitOrder"):
                return dict(
                    self.exchange.create_order(symbol, "limit", side, amount, tp_price, params)
                )
            # Fallback: reduce-only limit at TP, plus takeProfit/takeProfitPrice hints
            # for venues that attach TP via create_order (XT/WEEX/Toobit).
            return self.create_order(
                symbol,
                side,
                "limit",
                amount,
                tp_price,
                client_order_id=client_order_id,
                reduce_only=reduce_only,
                params=params,
            )
        except ExchangeError:
            raise
        except Exception as exc:
            raise ExchangeError(f"place_take_profit failed: {exc}") from exc

    def amount_to_precision(self, symbol: str, amount: float, price: float) -> PrecisionResult:
        market = self._markets.get(symbol)
        if market is None and self._markets:
            # lazy: try load
            pass
        try:
            amt_s = self.exchange.amount_to_precision(symbol, amount)
            amount_f = float(amt_s)
        except Exception:
            step = market.amount_step if market else None
            amount_f = floor_to_step(amount, step) if step else amount
        if amount_f <= 0:
            return PrecisionResult(ok=False, reject_reason="below_min_size")
        min_amount = market.min_amount if market else 0.0
        min_cost = market.min_cost if market else 0.0
        # Prefer live market limits when available.
        try:
            raw = self.exchange.market(symbol)
            limits = (raw.get("limits") or {}).get("amount") or {}
            cost_limits = (raw.get("limits") or {}).get("cost") or {}
            min_amount = float(limits.get("min") or min_amount or 0.0)
            min_cost = float(cost_limits.get("min") or min_cost or 0.0)
        except Exception:
            pass
        if min_amount and amount_f < min_amount:
            return PrecisionResult(ok=False, reject_reason="below_min_amount")
        if price > 0 and min_cost and amount_f * price < min_cost:
            return PrecisionResult(ok=False, reject_reason="below_min_cost")
        return PrecisionResult(ok=True, amount=amount_f)

    def price_to_precision(self, symbol: str, price: float) -> PrecisionResult:
        try:
            px = float(self.exchange.price_to_precision(symbol, price))
        except Exception:
            market = self._markets.get(symbol)
            step = market.price_step if market else None
            px = floor_to_step(price, step) if step else price
        if px <= 0:
            return PrecisionResult(ok=False, reject_reason="invalid_price")
        return PrecisionResult(ok=True, price=px)
