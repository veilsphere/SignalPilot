"""In-process paper broker implementing :class:`ExchangeAdapter`.

Never calls private exchange endpoints. Fills use an injected ticker, or fall
back to the order price / signal price with a warning.
"""

from __future__ import annotations

import itertools
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Literal

from signalpilot.exchange.adapter import (
    CapabilityError,
    ExchangeError,
    MarketInfo,
    OrderSide,
    OrderType,
    PrecisionResult,
)
from signalpilot.exchange.capabilities import VenueCapabilities, get_capabilities

logger = logging.getLogger(__name__)


@dataclass
class PaperAccount:
    balance_usdt: float = 10_000.0
    positions: dict[str, dict[str, float]] = field(default_factory=dict)
    orders: dict[str, dict[str, Any]] = field(default_factory=dict)
    # symbol -> last ticker snapshot {last, bid, ask}
    tickers: dict[str, dict[str, float]] = field(default_factory=dict)


class PaperBroker:
    """Simulated exchange for paper mode (same method surface as live adapters)."""

    venue = "paper"
    mode: Literal["paper", "testnet", "live"] = "paper"

    def __init__(
        self,
        starting_balance_usdt: float = 10_000.0,
        *,
        max_slippage_pct: float = 0.15,
        amount_step: float = 0.0001,
        price_step: float = 0.01,
        min_amount: float = 0.0,
        min_cost: float = 0.0,
        allow_partial_fills: bool = False,
        underlying_venue: str = "binance",
    ) -> None:
        self.account = PaperAccount(balance_usdt=starting_balance_usdt)
        self.max_slippage_pct = max_slippage_pct
        self._available_quote: float | None = None
        self.amount_step = amount_step
        self.price_step = price_step
        self.min_amount = min_amount
        self.min_cost = min_cost
        self.allow_partial_fills = allow_partial_fills
        self.underlying_venue = underlying_venue
        self._markets: dict[str, MarketInfo] = {}
        self._id_seq = itertools.count(1)
        self._connected = False

    def reset(self, starting_balance_usdt: float = 10_000.0) -> None:
        self.account = PaperAccount(balance_usdt=starting_balance_usdt)
        self._markets.clear()

    def capabilities(self) -> VenueCapabilities:
        # Paper can simulate protective stops even when the underlying venue cannot.
        base = get_capabilities(self.underlying_venue)
        return VenueCapabilities(
            venue=base.venue,
            spot=True,
            usdt_swap=base.usdt_swap,
            sandbox_supported=False,
            set_leverage=True,
            set_margin_mode=True,
            fetch_positions=True,
            reduce_only=True,
            attached_sl_tp=True,
            client_order_id=True,
            notes="paper simulation",
        )

    def connect(self) -> None:
        self._connected = True

    def close(self) -> None:
        self._connected = False

    def load_markets(self) -> dict[str, MarketInfo]:
        if not self._markets:
            # Minimal default market so tests/smoke work without seeding.
            self.seed_market("BTC/USDT")
        return dict(self._markets)

    def seed_market(
        self,
        symbol: str,
        *,
        base: str | None = None,
        quote: str | None = None,
        amount_step: float | None = None,
        price_step: float | None = None,
        min_amount: float | None = None,
        min_cost: float | None = None,
    ) -> MarketInfo:
        if "/" in symbol:
            b, q = symbol.split("/", 1)
            b = b.split(":")[0]
            q = q.split(":")[0]
        else:
            b, q = base or symbol[:-4], quote or "USDT"
        info = MarketInfo(
            symbol=symbol,
            base=b,
            quote=q,
            amount_step=amount_step if amount_step is not None else self.amount_step,
            price_step=price_step if price_step is not None else self.price_step,
            min_amount=min_amount if min_amount is not None else self.min_amount,
            min_cost=min_cost if min_cost is not None else self.min_cost,
        )
        self._markets[symbol] = info
        return info

    def set_ticker(
        self,
        symbol: str,
        *,
        last: float | None = None,
        bid: float | None = None,
        ask: float | None = None,
    ) -> None:
        mid = last
        if mid is None and bid is not None and ask is not None:
            mid = (bid + ask) / 2.0
        if mid is None:
            raise ValueError("ticker needs last or bid+ask")
        self.account.tickers[symbol] = {
            "last": float(mid),
            "bid": float(bid if bid is not None else mid),
            "ask": float(ask if ask is not None else mid),
        }
        # Crossing limit orders may fill on ticker updates.
        self._try_fill_limits(symbol)

    def sync_time(self) -> None:
        return None

    def fetch_balance_quote(self, quote: str = "USDT") -> float:
        if quote.upper() != "USDT":
            raise ExchangeError(f"Paper broker only tracks USDT (got {quote})")
        return float(self.account.balance_usdt)

    def fetch_available_quote(self, quote: str = "USDT") -> float:
        """Free funds; tests may override with set_available_quote."""
        if self._available_quote is not None:
            if quote.upper() != "USDT":
                raise ExchangeError(f"Paper broker only tracks USDT (got {quote})")
            return float(self._available_quote)
        return self.fetch_balance_quote(quote)

    def set_available_quote(self, value: float | None) -> None:
        self._available_quote = None if value is None else float(value)

    def fetch_position(self, symbol: str) -> dict[str, Any] | None:
        pos = self.account.positions.get(symbol)
        if not pos or abs(pos.get("size", 0.0)) <= 0:
            return None
        return {
            "symbol": symbol,
            "size": pos["size"],
            "side": "long" if pos["size"] > 0 else "short",
            "entry_price": pos.get("entry_price", 0.0),
            "unrealized_pnl": 0.0,
        }

    def fetch_ticker(self, symbol: str) -> dict[str, Any]:
        tick = self.account.tickers.get(symbol)
        if tick is None:
            raise ExchangeError(f"No paper ticker for {symbol}; call set_ticker() or inject one")
        return {
            "symbol": symbol,
            "last": tick["last"],
            "bid": tick["bid"],
            "ask": tick["ask"],
            "timestamp": int(time.time() * 1000),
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
        self._ensure_market(symbol)
        prec = self.amount_to_precision(symbol, amount, price or 0.0)
        if not prec.ok or prec.amount is None:
            raise ExchangeError(prec.reject_reason or "precision_reject")
        amount = prec.amount
        if order_type == "limit":
            if price is None:
                raise ExchangeError("limit order requires price")
            p_res = self.price_to_precision(symbol, price)
            if not p_res.ok or p_res.price is None:
                raise ExchangeError(p_res.reject_reason or "price_precision_reject")
            price = p_res.price

        if client_order_id:
            existing = self._find_by_client_order_id(client_order_id)
            if existing is not None:
                return dict(existing)

        order_id = f"paper-{next(self._id_seq)}"
        order: dict[str, Any] = {
            "id": order_id,
            "clientOrderId": client_order_id or f"c-{uuid.uuid4().hex[:12]}",
            "symbol": symbol,
            "side": side,
            "type": order_type,
            "amount": amount,
            "price": price,
            "filled": 0.0,
            "remaining": amount,
            "status": "open",
            "reduceOnly": reduce_only,
            "params": dict(params or {}),
            "average": None,
            "timestamp": int(time.time() * 1000),
        }
        self.account.orders[order_id] = order

        if order_type == "market":
            self._fill_market(order)
        else:
            self._try_fill_limit(order)
        return dict(order)

    def fetch_order(
        self, order_id: str, symbol: str | None = None, *, client_order_id: str | None = None
    ) -> dict[str, Any] | None:
        if client_order_id:
            found = self._find_by_client_order_id(client_order_id)
            return dict(found) if found else None
        order = self.account.orders.get(order_id)
        if order is None:
            return None
        if symbol and order["symbol"] != symbol:
            return None
        return dict(order)

    def fetch_open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for order in self.account.orders.values():
            if order["status"] != "open":
                continue
            if symbol and order["symbol"] != symbol:
                continue
            out.append(dict(order))
        return out

    def cancel_order(
        self,
        order_id: str,
        symbol: str | None = None,
        *,
        client_order_id: str | None = None,
        stop: bool = False,
    ) -> dict[str, Any]:
        _ = stop
        order = None
        if client_order_id:
            order = self._find_by_client_order_id(client_order_id)
        else:
            order = self.account.orders.get(order_id)
        if order is None:
            raise ExchangeError(f"Order not found: {order_id or client_order_id}")
        if symbol and order["symbol"] != symbol:
            raise ExchangeError("symbol mismatch on cancel")
        if order["status"] == "open":
            params = order.get("params") or {}
            race = params.get("fill_during_cancel")
            if race is not None:
                race_qty = min(float(race), float(order.get("remaining") or 0))
                if race_qty > 0:
                    tick = self.account.tickers.get(order["symbol"])
                    px = float(order.get("price") or 0) or (
                        tick["last"] if tick else float(params.get("signal_price") or 0)
                    )
                    if px > 0:
                        self._apply_fill(order, race_qty, px)
            if order["status"] == "open":
                order["status"] = "canceled"
                order["remaining"] = 0.0
        return dict(order)

    def set_leverage_and_margin(
        self, symbol: str, leverage: int, margin_mode: Literal["isolated", "cross"]
    ) -> None:
        if leverage < 1:
            raise ExchangeError("leverage must be >= 1")
        # Paper accepts any leverage/margin for simulation.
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
        # KuCoin-like shape: top-level stop/stopPrice so venue_truth coverage checks
        # see the order (params alone are not enough for the fetch_open_orders path).
        stop_dir: Literal["up", "down"] = "down" if side == "sell" else "up"
        order = self.create_order(
            symbol,
            side,
            "limit",
            amount,
            stop_price,
            client_order_id=client_order_id,
            reduce_only=reduce_only,
            params={"stopPrice": stop_price, "stop": stop_dir},
        )
        stored = self.account.orders.get(str(order.get("id") or ""))
        if stored is not None:
            stored["stopPrice"] = float(stop_price)
            stored["stop"] = stop_dir
            return dict(stored)
        order["stopPrice"] = float(stop_price)
        order["stop"] = stop_dir
        return order

    def _fetch_open_stop_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        """Paper mirror of KuCoin stop-list fetch (lots == amount when multiplier is 1)."""
        out: list[dict[str, Any]] = []
        for order in self.account.orders.values():
            if str(order.get("status") or "") != "open":
                continue
            if symbol and order.get("symbol") != symbol:
                continue
            params = order.get("params") or {}
            stop_px = order.get("stopPrice", params.get("stopPrice"))
            stop_dir = order.get("stop", params.get("stop"))
            if stop_px is None and not stop_dir:
                continue
            row = dict(order)
            row["size"] = float(order.get("amount") or 0.0)
            row["stopPrice"] = float(stop_px) if stop_px is not None else None
            if stop_dir is True:
                row["stop"] = "down" if order.get("side") == "sell" else "up"
            elif stop_dir:
                row["stop"] = str(stop_dir)
            row.setdefault("status", "untriggered")
            out.append(row)
        return out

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
        return self.create_order(
            symbol,
            side,
            "limit",
            amount,
            tp_price,
            client_order_id=client_order_id,
            reduce_only=reduce_only,
            params={"takeProfitPrice": tp_price, "tp": True},
        )

    def amount_to_precision(self, symbol: str, amount: float, price: float) -> PrecisionResult:
        market = self._ensure_market(symbol)
        step = market.amount_step or self.amount_step
        if step and step > 0:
            from signalpilot.risk.sizing import floor_to_step

            amount = floor_to_step(amount, step)
        if amount <= 0:
            return PrecisionResult(ok=False, reject_reason="below_min_size")
        if market.min_amount and amount < market.min_amount:
            return PrecisionResult(ok=False, reject_reason="below_min_amount")
        if price > 0 and market.min_cost and amount * price < market.min_cost:
            return PrecisionResult(ok=False, reject_reason="below_min_cost")
        return PrecisionResult(ok=True, amount=amount)

    def price_to_precision(self, symbol: str, price: float) -> PrecisionResult:
        market = self._ensure_market(symbol)
        step = market.price_step or self.price_step
        if step and step > 0:
            from signalpilot.risk.sizing import floor_to_step

            price = floor_to_step(price, step)
        if price <= 0:
            return PrecisionResult(ok=False, reject_reason="invalid_price")
        return PrecisionResult(ok=True, price=price)

    def supports_client_order_id(self) -> bool:
        return True

    # -- internals -----------------------------------------------------------------

    def _ensure_market(self, symbol: str) -> MarketInfo:
        if symbol not in self._markets:
            return self.seed_market(symbol)
        return self._markets[symbol]

    def _find_by_client_order_id(self, client_order_id: str) -> dict[str, Any] | None:
        for order in self.account.orders.values():
            if order.get("clientOrderId") == client_order_id:
                return order
        return None

    def _fill_market(self, order: dict[str, Any]) -> None:
        symbol = order["symbol"]
        tick = self.account.tickers.get(symbol)
        side: OrderSide = order["side"]
        if tick is None:
            # Deterministic fallback: fill at limit/price hint if provided via params.
            fill_price = order.get("price") or (order.get("params") or {}).get("signal_price")
            if fill_price is None:
                raise ExchangeError(
                    f"No ticker for market fill on {symbol}; inject ticker or signal_price"
                )
            logger.warning("Paper market fill for %s using signal/order price (no ticker)", symbol)
            fill_price = float(fill_price)
        else:
            fill_price = tick["ask"] if side == "buy" else tick["bid"]
            ref = (order.get("params") or {}).get("signal_price")
            if ref is not None and float(ref) > 0:
                slip = abs(fill_price - float(ref)) / float(ref) * 100.0
                if slip > self.max_slippage_pct:
                    order["status"] = "rejected"
                    order["remaining"] = 0.0
                    order["reject_reason"] = "slippage_exceeded"
                    return
        self._apply_fill(order, order["amount"], fill_price)

    def _try_fill_limits(self, symbol: str) -> None:
        for order in list(self.account.orders.values()):
            if order["symbol"] == symbol and order["status"] == "open" and order["type"] == "limit":
                self._try_fill_limit(order)

    def _try_fill_limit(self, order: dict[str, Any]) -> None:
        if order["status"] != "open" or order["type"] != "limit":
            return
        # Stop orders wait until stop price is touched.
        params = order.get("params") or {}
        stop_price = params.get("stopPrice")
        tick = self.account.tickers.get(order["symbol"])
        if tick is None:
            return
        last = tick["last"]
        if stop_price is not None:
            sp = float(stop_price)
            if order["side"] == "sell" and last > sp:
                return
            if order["side"] == "buy" and last < sp:
                return
        price = float(order["price"])
        crossed = (order["side"] == "buy" and tick["ask"] <= price) or (
            order["side"] == "sell" and tick["bid"] >= price
        )
        if crossed:
            self._apply_fill(order, order["remaining"], price)

    def _apply_fill(self, order: dict[str, Any], qty: float, price: float) -> None:
        if qty <= 0:
            return
        symbol = order["symbol"]
        signed = qty if order["side"] == "buy" else -qty
        if order.get("reduceOnly"):
            pos = self.account.positions.get(symbol)
            if not pos:
                order["status"] = "rejected"
                order["reject_reason"] = "no_position_to_reduce"
                order["remaining"] = 0.0
                return
            # Clamp to position size.
            if pos["size"] > 0 and signed < 0:
                qty = min(qty, pos["size"])
                signed = -qty
            elif pos["size"] < 0 and signed > 0:
                qty = min(qty, abs(pos["size"]))
                signed = qty
            else:
                order["status"] = "rejected"
                order["reject_reason"] = "reduce_only_side_mismatch"
                order["remaining"] = 0.0
                return

        notional = qty * price
        if order["side"] == "buy" and not order.get("reduceOnly"):
            if notional > self.account.balance_usdt:
                order["status"] = "rejected"
                order["reject_reason"] = "insufficient_balance"
                order["remaining"] = 0.0
                return
            self.account.balance_usdt -= notional
        elif order["side"] == "sell" and not order.get("reduceOnly"):
            self.account.balance_usdt += notional

        pos = self.account.positions.get(symbol)
        if pos is None:
            self.account.positions[symbol] = {"size": signed, "entry_price": price}
        else:
            new_size = pos["size"] + signed
            if abs(new_size) < 1e-12:
                # Flatten: credit proceeds for closing buys/sells already handled above
                # for non-reduce; for reduce_only credit PnL roughly.
                if order.get("reduceOnly"):
                    entry = pos.get("entry_price", price)
                    # Closing long (sell): + qty*price, restore margin approx qty*entry
                    if signed < 0:
                        self.account.balance_usdt += qty * price
                    else:
                        # closing short
                        self.account.balance_usdt += qty * (2 * entry - price)
                del self.account.positions[symbol]
            else:
                # Update average entry for adds in same direction.
                if (pos["size"] > 0 and signed > 0) or (pos["size"] < 0 and signed < 0):
                    total = abs(pos["size"]) * pos["entry_price"] + abs(signed) * price
                    pos["entry_price"] = total / abs(new_size)
                pos["size"] = new_size
                if order.get("reduceOnly"):
                    if signed < 0:
                        self.account.balance_usdt += qty * price
                    else:
                        entry = pos.get("entry_price", price)
                        self.account.balance_usdt += qty * (2 * entry - price)

        order["filled"] = float(order["filled"]) + qty
        order["remaining"] = max(0.0, float(order["amount"]) - float(order["filled"]))
        order["average"] = price
        order["status"] = "closed" if order["remaining"] <= 1e-12 else "open"


def paper_requires_running_state() -> None:
    """Helper documenting that live adapters must not place while stopped."""
    raise CapabilityError("paper helper only")
