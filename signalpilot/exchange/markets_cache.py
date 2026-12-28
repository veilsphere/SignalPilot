"""Refreshable cache of venue market increments for every supported exchange.

Values are taken from the exchange itself (native fields or ccxt precision/limits).
Nothing is invented: if a size step or price tick is missing, the cache records
that gap and order placement must fail that order honestly.

The live cache lives under the install data directory (``markets-cache.json``)
and is refreshed on worker startup, when stale, and when a symbol is missing.
A committed snapshot under this package is only a regenerable seed for tests
and offline bootstrap — never the only source of truth.
"""

from __future__ import annotations

import json
import logging
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from signalpilot.exchange.adapter import MarketInfo
from signalpilot.exchange.precision import format_increment, increment_decimals, increment_from_raw

logger = logging.getLogger(__name__)

CACHE_VERSION = 1
DEFAULT_MAX_AGE = timedelta(hours=6)
SNAPSHOT_NAME = "markets_cache_snapshot.json"
CACHE_FILENAME = "markets-cache.json"

# Venue raw-info keys. Used only to copy a value the exchange already published.
_AMOUNT_KEYS = (
    "baseIncrement",
    "base_increment",
    "lotSize",
    "lot_size",
    "qtyStep",
    "qty_step",
    "stepSize",
    "step_size",
    "quantityIncrement",
    "quantity_increment",
    "amountIncrement",
    "amount_increment",
    "tradeIncrement",
)
_PRICE_KEYS = (
    "priceIncrement",
    "price_increment",
    "tickSize",
    "tick_size",
    "priceStep",
    "price_step",
    "tickSizeIncrement",
)
_MIN_AMOUNT_KEYS = (
    "baseMinSize",
    "base_min_size",
    "minQty",
    "min_qty",
    "minVolume",
    "min_volume",
    "minTradeVolume",
    "minSize",
    "min_size",
)
_MIN_COST_KEYS = ("quoteMinSize", "quote_min_size", "minNotional", "min_notional", "minCost")
_QUOTE_INCR_KEYS = ("quoteIncrement", "quote_increment", "quoteStep", "quote_step")


def snapshot_path() -> Path:
    return Path(__file__).resolve().parent / SNAPSHOT_NAME


def cache_path_for_data_dir(data_dir: Path) -> Path:
    return Path(data_dir) / CACHE_FILENAME


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso(ts: datetime) -> str:
    return ts.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    text = str(raw).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def increment_string_from_precision(value: Any) -> str | None:
    """Turn a venue precision value into an exact increment string.

    ccxt may give a step (``0.01``) or a decimal count (``2`` or ``8``). Integer
    counts in ``0..18`` become ``10**(-n)``. Values already < 1 are treated as steps.
    """
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int) or (isinstance(value, float) and value == int(value)):
        n = int(value)
        if 0 <= n <= 18:
            from decimal import Decimal

            inc = Decimal("1").scaleb(-n)
            return format_increment(inc, inc)
    inc = increment_from_raw(value)
    if inc is None:
        return None
    return format_increment(inc, inc)


def increment_string(value: Any) -> str | None:
    inc = increment_from_raw(value)
    if inc is None:
        return None
    return format_increment(inc, inc)


def _first_increment(raw: dict[str, Any], keys: Iterable[str]) -> str | None:
    for key in keys:
        if key in raw and raw[key] not in (None, ""):
            found = increment_string(raw[key])
            if found:
                return found
    return None


def _first_raw(raw: dict[str, Any], keys: Iterable[str]) -> str | None:
    for key in keys:
        if key in raw and raw[key] not in (None, ""):
            found = increment_string(raw[key])
            if found:
                return found
            # min sizes may be integers like "1"
            try:
                text = str(raw[key]).strip()
                if text:
                    return increment_string(text) or text
            except Exception:
                continue
    return None


def extract_from_ccxt_market(market: dict[str, Any]) -> dict[str, str | None]:
    """Copy increments out of a ccxt market dict. Skips keys the venue omitted."""
    info = market.get("info") if isinstance(market.get("info"), dict) else {}
    limits = market.get("limits") if isinstance(market.get("limits"), dict) else {}
    amount_limits = limits.get("amount") if isinstance(limits.get("amount"), dict) else {}
    cost_limits = limits.get("cost") if isinstance(limits.get("cost"), dict) else {}
    precision = market.get("precision") if isinstance(market.get("precision"), dict) else {}
    amount = _first_increment(info, _AMOUNT_KEYS)
    price = _first_increment(info, _PRICE_KEYS)
    if amount is None and precision.get("amount") is not None:
        amount = increment_string_from_precision(precision.get("amount"))
    if price is None and precision.get("price") is not None:
        price = increment_string_from_precision(precision.get("price"))
    min_amount = _first_raw(info, _MIN_AMOUNT_KEYS) or increment_string(amount_limits.get("min"))
    min_cost = _first_raw(info, _MIN_COST_KEYS) or increment_string(cost_limits.get("min"))
    quote_inc = _first_increment(info, _QUOTE_INCR_KEYS)
    return {
        "amount_increment": amount,
        "price_increment": price,
        "min_amount": min_amount,
        "min_cost": min_cost,
        "quote_increment": quote_inc,
    }


def extract_from_market_info(info: MarketInfo) -> dict[str, str | None]:
    amount = increment_string(getattr(info, "amount_increment", None)) or increment_string(
        getattr(info, "amount_step", None)
    )
    if amount is None and getattr(info, "amount_precision", None) is not None:
        amount = increment_string_from_precision(info.amount_precision)
    price = increment_string(getattr(info, "price_increment", None)) or increment_string(
        getattr(info, "price_step", None)
    )
    if price is None and getattr(info, "price_precision", None) is not None:
        price = increment_string_from_precision(info.price_precision)
    min_amount = (
        increment_string(getattr(info, "min_amount", None))
        if getattr(info, "min_amount", 0)
        else None
    )
    min_cost = (
        increment_string(getattr(info, "min_cost", None)) if getattr(info, "min_cost", 0) else None
    )
    return {
        "amount_increment": amount,
        "price_increment": price,
        "min_amount": min_amount,
        "min_cost": min_cost,
        "quote_increment": None,
    }


def apply_increments_to_info(info: MarketInfo, extracted: dict[str, str | None]) -> MarketInfo:
    """Return a copy of ``info`` with exact increment strings filled from extracted values."""
    amount = extracted.get("amount_increment") or info.amount_increment
    price = extracted.get("price_increment") or info.price_increment
    min_amount_s = extracted.get("min_amount")
    min_cost_s = extracted.get("min_cost")
    amount_step = (
        float(increment_from_raw(amount)) if increment_from_raw(amount) else info.amount_step
    )
    price_step = float(increment_from_raw(price)) if increment_from_raw(price) else info.price_step
    min_amount = float(increment_from_raw(min_amount_s) or 0) if min_amount_s else info.min_amount
    min_cost = float(increment_from_raw(min_cost_s) or 0) if min_cost_s else info.min_cost
    return MarketInfo(
        symbol=info.symbol,
        base=info.base,
        quote=info.quote,
        amount_precision=increment_decimals(increment_from_raw(amount))
        if increment_from_raw(amount)
        else info.amount_precision,
        price_precision=increment_decimals(increment_from_raw(price))
        if increment_from_raw(price)
        else info.price_precision,
        amount_step=amount_step,
        price_step=price_step,
        amount_increment=amount,
        price_increment=price,
        min_amount=min_amount,
        min_cost=min_cost,
        active=info.active,
    )


@dataclass
class CachedMarket:
    venue: str
    market_type: str
    symbol: str
    amount_increment: str | None = None
    price_increment: str | None = None
    min_amount: str | None = None
    min_cost: str | None = None
    quote_increment: str | None = None
    contract_multiplier: str | None = None
    fetched_at: str = ""
    source: str = ""

    def key(self) -> str:
        return cache_key(self.venue, self.market_type, self.symbol)

    def has_amount_increment(self) -> bool:
        return increment_from_raw(self.amount_increment) is not None

    def has_price_increment(self) -> bool:
        return increment_from_raw(self.price_increment) is not None

    def is_fresh(
        self, *, now: datetime | None = None, max_age: timedelta = DEFAULT_MAX_AGE
    ) -> bool:
        fetched = _parse_iso(self.fetched_at)
        if fetched is None:
            return False
        current = now or _utc_now()
        return current - fetched <= max_age

    def to_market_info(self) -> MarketInfo:
        amount = increment_from_raw(self.amount_increment)
        price = increment_from_raw(self.price_increment)
        min_amount = increment_from_raw(self.min_amount)
        min_cost = increment_from_raw(self.min_cost)
        base, quote = "", ""
        if "/" in self.symbol:
            base, quote = self.symbol.split("/", 1)
        mult_raw = increment_from_raw(self.contract_multiplier)
        mult_f = float(mult_raw) if mult_raw is not None else None
        return MarketInfo(
            symbol=self.symbol,
            base=base,
            quote=quote,
            amount_precision=increment_decimals(amount) if amount else None,
            price_precision=increment_decimals(price) if price else None,
            amount_step=float(amount) if amount else None,
            price_step=float(price) if price else None,
            amount_increment=self.amount_increment,
            price_increment=self.price_increment,
            min_amount=float(min_amount) if min_amount else 0.0,
            min_cost=float(min_cost) if min_cost else 0.0,
            active=True,
            contract_multiplier=mult_f,
        )


def cache_key(venue: str, market_type: str, symbol: str) -> str:
    return f"{str(venue).lower()}:{str(market_type).lower()}:{str(symbol).upper()}"


def _record_from_dict(raw: dict[str, Any]) -> CachedMarket:
    return CachedMarket(
        venue=str(raw.get("venue") or ""),
        market_type=str(raw.get("market_type") or ""),
        symbol=str(raw.get("symbol") or ""),
        amount_increment=raw.get("amount_increment"),
        price_increment=raw.get("price_increment"),
        min_amount=raw.get("min_amount"),
        min_cost=raw.get("min_cost"),
        quote_increment=raw.get("quote_increment"),
        contract_multiplier=raw.get("contract_multiplier"),
        fetched_at=str(raw.get("fetched_at") or ""),
        source=str(raw.get("source") or ""),
    )


class MarketsCache:
    """On-disk increment cache. Atomic writes. Stale records are refreshable."""

    def __init__(self, path: Path, *, snapshot: Path | None = None) -> None:
        self.path = Path(path)
        self.snapshot = snapshot if snapshot is not None else snapshot_path()
        self._markets: dict[str, CachedMarket] = {}
        self._loaded = False

    @classmethod
    def for_data_dir(cls, data_dir: Path, *, snapshot: Path | None = None) -> MarketsCache:
        return cls(cache_path_for_data_dir(data_dir), snapshot=snapshot)

    def load(self, *, seed_snapshot: bool = True) -> None:
        if self._loaded:
            return
        self._markets = {}
        if seed_snapshot and self.snapshot.is_file():
            self._merge_file(self.snapshot, mark_unfresh=True)
        if self.path.is_file():
            self._merge_file(self.path, mark_unfresh=False)
        self._loaded = True

    def _merge_file(self, path: Path, *, mark_unfresh: bool) -> None:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("markets cache unreadable %s: %s", path, exc)
            return
        rows = payload.get("markets") if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            return
        for item in rows:
            if not isinstance(item, dict):
                continue
            rec = _record_from_dict(item)
            if not rec.venue or not rec.symbol:
                continue
            if mark_unfresh:
                # Snapshot is a seed, not a live fetch. Keep values, force refresh by age.
                rec = CachedMarket(
                    **{**asdict(rec), "fetched_at": rec.fetched_at or "1970-01-01T00:00:00Z"}
                )
            self._markets[rec.key()] = rec

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": CACHE_VERSION,
            "updated_at": _iso(_utc_now()),
            "markets": [asdict(m) for m in sorted(self._markets.values(), key=lambda r: r.key())],
        }
        data = json.dumps(payload, indent=2, sort_keys=False) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            prefix="markets-cache-", suffix=".json", dir=str(self.path.parent)
        )
        tmp = Path(tmp_name)
        try:
            import os

            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(data)
            tmp.replace(self.path)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise

    def write_snapshot(self, path: Path | None = None) -> Path:
        """Regenerate the committed snapshot from the current in-memory cache."""
        dest = Path(path) if path is not None else self.snapshot
        dest.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": CACHE_VERSION,
            "generated_at": _iso(_utc_now()),
            "note": "Regenerable seed only. Runtime must refresh from the live exchange.",
            "markets": [asdict(m) for m in sorted(self._markets.values(), key=lambda r: r.key())],
        }
        dest.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        return dest

    def get(self, venue: str, market_type: str, symbol: str) -> CachedMarket | None:
        self.load()
        return self._markets.get(cache_key(venue, market_type, symbol))

    def put(self, record: CachedMarket) -> None:
        self.load(seed_snapshot=False)
        self._markets[record.key()] = record

    def put_from_info(
        self,
        *,
        venue: str,
        market_type: str,
        info: MarketInfo,
        source: str,
        extra: dict[str, str | None] | None = None,
        fetched_at: datetime | None = None,
    ) -> CachedMarket:
        extracted = extract_from_market_info(info)
        if extra:
            for key, value in extra.items():
                if value:
                    extracted[key] = value
        rec = CachedMarket(
            venue=str(venue).lower(),
            market_type=str(market_type).lower(),
            symbol=str(info.symbol).upper(),
            amount_increment=extracted.get("amount_increment"),
            price_increment=extracted.get("price_increment"),
            min_amount=extracted.get("min_amount"),
            min_cost=extracted.get("min_cost"),
            quote_increment=extracted.get("quote_increment"),
            fetched_at=_iso(fetched_at or _utc_now()),
            source=source,
        )
        self.put(rec)
        return rec

    def refresh_from_markets(
        self,
        markets: dict[str, MarketInfo],
        *,
        venue: str,
        market_type: str,
        source: str,
    ) -> int:
        """Store every market the adapter just loaded. Returns the number written."""
        now = _utc_now()
        count = 0
        for info in markets.values():
            if not getattr(info, "symbol", None):
                continue
            self.put_from_info(
                venue=venue,
                market_type=market_type,
                info=info,
                source=source,
                fetched_at=now,
            )
            count += 1
        if count:
            self.save()
        return count

    def refresh_from_adapter(
        self,
        adapter: Any,
        *,
        venue: str,
        market_type: str,
        force_reload: bool = False,
    ) -> int:
        if force_reload and hasattr(adapter, "_markets"):
            try:
                adapter._markets = {}
            except Exception:
                pass
        markets = adapter.load_markets()
        source = f"{venue}.{market_type}.load_markets"
        if not isinstance(markets, dict):
            return 0
        return self.refresh_from_markets(
            markets, venue=venue, market_type=market_type, source=source
        )

    def ensure_market(
        self,
        *,
        venue: str,
        market_type: str,
        symbol: str,
        loader: Callable[[], dict[str, MarketInfo]],
        max_age: timedelta = DEFAULT_MAX_AGE,
        now: datetime | None = None,
    ) -> CachedMarket | None:
        """Return a fresh cached market, fetching from the exchange when needed.

        If the symbol is missing or stale, ``loader`` (typically ``adapter.load_markets``)
        is called and the cache is updated. Returns None when the market or its
        increments still cannot be obtained.
        """
        self.load()
        current = now or _utc_now()
        rec = self.get(venue, market_type, symbol)
        if (
            rec is not None
            and rec.is_fresh(now=current, max_age=max_age)
            and rec.has_amount_increment()
        ):
            return rec
        try:
            markets = loader()
        except Exception as exc:
            logger.warning(
                "markets cache refresh failed %s %s %s: %s", venue, market_type, symbol, exc
            )
            return rec if rec is not None and rec.has_amount_increment() else None
        if isinstance(markets, dict):
            self.refresh_from_markets(
                markets,
                venue=venue,
                market_type=market_type,
                source=f"{venue}.{market_type}.load_markets",
            )
        return self.get(venue, market_type, symbol)
