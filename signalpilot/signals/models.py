"""Normalized signal models and tolerant mapper (API v2 + legacy fallback)."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger(__name__)

SignalStatus = Literal["open", "partial", "closed", "cancelled", "expired", "unknown"]
SignalSide = Literal["long", "short"]
SignalChannel = Literal["live", "paper"]
MarketType = Literal["spot", "usdt_swap"]


class TakeProfitLevel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    price: float
    portion: float | None = None
    id: str | None = None
    hit_at: datetime | None = None


class EntryZone(BaseModel):
    model_config = ConfigDict(extra="forbid")

    low: float
    high: float


class NormalizedSignal(BaseModel):
    """Tolerant normalized signal. Optional fields; ``id`` required after normalize."""

    model_config = ConfigDict(extra="forbid")

    id: str
    strategy_id: str | None = None
    strategy_name: str | None = None
    symbol: str | None = None
    exchange: str | None = None
    market_type: MarketType | None = None
    leverage: float | None = None
    side: SignalSide | None = None
    entry: float | None = None
    entry_zone: EntryZone | None = None
    entries: list[float] | None = None
    sl: float | None = None
    # Stop at entry time. ``sl`` moves to breakeven after TP1 on the site, so sizing
    # must use this when the site exposes it (falls back to ``sl`` in the sizer).
    initial_sl: float | None = None
    sl_updated_at: datetime | None = None
    # Percent of ACCOUNT to risk on this trade (per strategy, resolved by MyTraderBot).
    # NOT the payload's ``risk_pct``, which is the stop distance in %.
    account_risk_pct: float | None = None
    # Stop distance in % (canonical ``risk_pct``). Never confuse with account_risk_pct.
    risk_pct: float | None = None
    tps: list[TakeProfitLevel] = Field(default_factory=list)
    timeframe: str | None = None
    score: float | None = None
    status: SignalStatus = "unknown"
    channel: SignalChannel | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    expires_at: datetime | None = None
    closed_at: datetime | None = None
    close_reason: str | None = None
    close_price: float | None = None
    site_stats: dict[str, Any] | None = None
    raw: dict[str, Any] = Field(default_factory=dict)

    def raw_hash(self) -> str:
        return hash_raw(self.raw)

    def looks_truncated(self) -> bool:
        """Heuristic: list payloads often omit SL/TPs — refresh via GET /ext/signals/{id}."""
        return self.sl is None or not self.tps


class SignalListPage(BaseModel):
    """Cursor page from GET /ext/signals (v2) or a legacy single-shot envelope."""

    model_config = ConfigDict(extra="forbid")

    items: list[NormalizedSignal] = Field(default_factory=list)
    next_cursor: str | None = None
    has_more: bool = False
    server_time: str | None = None
    raw_items: list[dict[str, Any]] = Field(default_factory=list)


def hash_raw(raw: dict[str, Any]) -> str:
    canonical = json.dumps(raw, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _pick(raw: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in raw and raw[key] is not None and raw[key] != "":
            return raw[key]
    return None


def _as_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _parse_dt(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value
    if isinstance(value, (int, float)):
        # Heuristic: ms vs s epoch.
        ts = float(value)
        if ts > 1e12:
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=UTC)
    if isinstance(value, str):
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt
    return None


# Live MyTraderBot v2 is English-only; keep Persian aliases for legacy payloads.
_SIDE_LONG = frozenset(
    {
        "long",
        "buy",
        "b",
        "l",
        "خرید",
        "خريد",  # alternate yeh form
    }
)
_SIDE_SHORT = frozenset(
    {
        "short",
        "sell",
        "s",
        "فروش",
    }
)

_STATUS_OPEN = frozenset(
    {
        "open",
        "opened",
        "active",
        "running",
        "live",
        "باز",
        "فعال",
    }
)
# Documented English contract includes ``partial`` (still working / size left).
_STATUS_PARTIAL = frozenset(
    {
        "partial",
        "partially_filled",
        "partially-filled",
        "جزئی",
        "جزئي",
    }
)
_STATUS_CLOSED = frozenset(
    {
        "closed",
        "close",
        "win",
        "won",
        "loss",
        "lost",
        "برد",  # win
        "باخت",  # loss
        "بسته",
        "manual",
        "manually_closed",
        "manual_close",
        "manually closed",
        "closed_manual",
        "بسته دستی",
        "بسته شدن دستی",
    }
)
_STATUS_CANCELLED = frozenset(
    {
        "cancelled",
        "canceled",
        "لغو",
        "کنسل",
        "manual_cancel",
        "manually_cancelled",
        "manually_canceled",
        "cancelled_manual",
    }
)
_STATUS_EXPIRED = frozenset({"expired", "منقضی", "منقضي"})

_LIFECYCLE_CLOSED = frozenset(
    {
        "sl",
        "tp",
        "tp1",
        "tp2",
        "tp3",
        "tp4",
        "بسته زودهنگام",  # early close
        "بسته",
    }
)


def _normalize_side(value: Any) -> SignalSide | None:
    if value is None:
        return None
    text = str(value).strip()
    text_l = text.lower()
    if text in _SIDE_LONG or text_l in _SIDE_LONG:
        return "long"
    if text in _SIDE_SHORT or text_l in _SIDE_SHORT:
        return "short"
    return None


def _infer_side_from_levels(entry: float | None, sl: float | None) -> SignalSide | None:
    """Fallback only: SL above entry ⇒ short; below ⇒ long. Equal ⇒ ambiguous."""
    if entry is None or sl is None:
        return None
    if sl > entry:
        return "short"
    if sl < entry:
        return "long"
    return None


def _lifecycle_implies_closed(value: Any) -> bool:
    if value is None or value == "":
        return False
    text = str(value).strip()
    text_l = text.lower()
    if text in _LIFECYCLE_CLOSED or text_l in _LIFECYCLE_CLOSED:
        return True
    if "بسته" in text:
        return True
    if text_l.startswith("tp") and text_l[2:].isdigit():
        return True
    return False


def _status_from_label(value: Any) -> SignalStatus | None:
    if value is None or value == "":
        return None
    text = str(value).strip()
    text_l = text.lower()
    if text in _STATUS_OPEN or text_l in _STATUS_OPEN:
        return "open"
    if text in _STATUS_PARTIAL or text_l in _STATUS_PARTIAL:
        return "partial"
    if text in _STATUS_CLOSED or text_l in _STATUS_CLOSED:
        return "closed"
    if text in _STATUS_CANCELLED or text_l in _STATUS_CANCELLED:
        return "cancelled"
    if text in _STATUS_EXPIRED or text_l in _STATUS_EXPIRED:
        return "expired"
    if "manual" in text_l and ("cancel" in text_l or "لغو" in text or "کنسل" in text):
        return "cancelled"
    if "manual" in text_l and ("close" in text_l or "closed" in text_l or "بسته" in text):
        return "closed"
    if text_l == "unknown":
        return "unknown"
    return None


def _normalize_status(value: Any, *, raw: dict[str, Any] | None = None) -> SignalStatus:
    """Map status labels; if ``closed_at`` is set, result is ``closed`` or ``cancelled``."""
    raw = raw or {}
    labeled = _status_from_label(value)

    if _pick(raw, "closed_at", "closedAt") is not None:
        if labeled == "cancelled":
            return "cancelled"
        return "closed"

    if _lifecycle_implies_closed(_pick(raw, "lifecycle_status", "lifecycleStatus")):
        return "closed"

    if labeled is not None:
        return labeled
    return "unknown"


def _normalize_channel(value: Any) -> SignalChannel | None:
    if value is None or value == "":
        return None
    text = str(value).strip().lower()
    if text in ("live", "paper"):
        return text  # type: ignore[return-value]
    return None


def _normalize_market_type(value: Any) -> MarketType | None:
    if value is None or value == "":
        return None
    text = str(value).strip().lower().replace("-", "_")
    if text in ("spot", "usdt_swap"):
        return text  # type: ignore[return-value]
    if text in ("swap", "perp", "perpetual", "futures", "usdt-m", "usdt_m"):
        return "usdt_swap"
    return None


def _parse_entry_zone(raw: dict[str, Any]) -> EntryZone | None:
    zone = _pick(raw, "entry_zone", "entryZone", "zone")
    if isinstance(zone, dict):
        low = _as_float(_pick(zone, "low", "min", "from", "start"))
        high = _as_float(_pick(zone, "high", "max", "to", "end"))
        if low is not None and high is not None:
            return EntryZone(low=min(low, high), high=max(low, high))
    low = _as_float(_pick(raw, "entry_low", "entryLow", "zone_low"))
    high = _as_float(_pick(raw, "entry_high", "entryHigh", "zone_high"))
    if low is not None and high is not None:
        return EntryZone(low=min(low, high), high=max(low, high))
    return None


def _parse_entries(raw: dict[str, Any]) -> list[float] | None:
    entries = _pick(raw, "entries", "entry_prices", "entryPrices")
    if isinstance(entries, list):
        out: list[float] = []
        for item in entries:
            if isinstance(item, dict):
                price = _as_float(_pick(item, "price", "entry", "value"))
            else:
                price = _as_float(item)
            if price is not None:
                out.append(price)
        return out or None
    return None


def _tp_from_item(item: Any, default_id: str | None = None) -> TakeProfitLevel | None:
    if isinstance(item, dict):
        price = _as_float(_pick(item, "price", "tp", "target", "value", "take_profit"))
        if price is None:
            return None
        portion = _as_float(_pick(item, "portion", "pct", "percent", "weight", "size"))
        tp_id = _as_str(_pick(item, "id", "tp_id", "name")) or default_id
        hit_at = _parse_dt(_pick(item, "hit_at", "hitAt"))
        return TakeProfitLevel(price=price, portion=portion, id=tp_id, hit_at=hit_at)
    price = _as_float(item)
    if price is None:
        return None
    return TakeProfitLevel(price=price, id=default_id)


def _parse_tps(raw: dict[str, Any]) -> list[TakeProfitLevel]:
    tps: list[TakeProfitLevel] = []
    for key in ("tps", "take_profits", "takeProfits", "targets", "tp_list"):
        value = raw.get(key)
        if isinstance(value, list):
            for i, item in enumerate(value, start=1):
                level = _tp_from_item(item, default_id=f"tp{i}")
                if level is not None:
                    tps.append(level)
            if tps:
                return tps

    single = _pick(raw, "tp", "take_profit", "takeProfit", "target")
    if isinstance(single, list):
        for i, item in enumerate(single, start=1):
            level = _tp_from_item(item, default_id=f"tp{i}")
            if level is not None:
                tps.append(level)
        if tps:
            return tps
    if single is not None and not isinstance(single, (dict, list)):
        level = _tp_from_item(single, default_id="tp1")
        if level is not None:
            tps.append(level)

    # tp1 / tp2 / … numbered fields
    numbered: list[tuple[int, TakeProfitLevel]] = []
    for key, value in raw.items():
        key_l = str(key).lower()
        if key_l.startswith("tp") and key_l[2:].isdigit():
            idx = int(key_l[2:])
            level = _tp_from_item(value, default_id=f"tp{idx}")
            if level is not None:
                # Legacy parallel hit timestamps: tp1_hit_at, …
                hit = _parse_dt(raw.get(f"tp{idx}_hit_at") or raw.get(f"tp{idx}HitAt"))
                if hit is not None and level.hit_at is None:
                    level = level.model_copy(update={"hit_at": hit})
                numbered.append((idx, level))
    if numbered:
        numbered.sort(key=lambda x: x[0])
        return [level for _, level in numbered]

    return tps


def _parse_initial_sl(raw: dict[str, Any]) -> float | None:
    direct = _as_float(
        _pick(raw, "initial_sl", "initialSl", "initial_stop", "initialStop", "initial_stop_loss")
    )
    if direct is not None:
        return direct
    for key in ("market_context", "marketContext"):
        ctx = raw.get(key)
        if isinstance(ctx, dict):
            nested = _as_float(_pick(ctx, "initial_sl", "initialSl", "initial_stop"))
            if nested is not None:
                return nested
    return None


def _parse_account_risk_pct(raw: dict[str, Any]) -> float | None:
    """Only the explicit account-risk keys. ``risk_pct`` is stop distance — never read here."""
    return _as_float(_pick(raw, "account_risk_pct", "accountRiskPct"))


def _parse_site_stats(raw: dict[str, Any]) -> dict[str, Any] | None:
    for key in ("site_stats", "siteStats", "stats", "performance", "strategy_stats"):
        value = raw.get(key)
        if isinstance(value, dict) and value:
            return dict(value)
    # Flatten common top-level site-reported fields if present.
    flat_keys = (
        "win_rate",
        "winRate",
        "profit_factor",
        "profitFactor",
        "trades",
        "trade_count",
        "closed_trades",
        "strategy_win_rate",
        "strategy_profit_factor",
        "strategy_closed_trades",
    )
    flat = {k: raw[k] for k in flat_keys if k in raw and raw[k] is not None}
    return flat or None


def normalize_signal(raw: Any) -> NormalizedSignal | None:
    """Map arbitrary API JSON to NormalizedSignal. Returns None if ``id`` cannot be resolved."""
    if not isinstance(raw, dict):
        logger.error("Dropping signal: payload is not an object")
        return None

    signal_id = _as_str(_pick(raw, "id", "signal_id", "signalId", "uuid"))
    if not signal_id:
        logger.error("Dropping signal: cannot resolve id from keys %s", sorted(raw.keys())[:20])
        return None

    strategy_id = _as_str(
        _pick(
            raw,
            "strategy_id",
            "strategyId",
            "library_strategy_id",
            "libraryStrategyId",
        )
    )
    strategy_name = _as_str(_pick(raw, "strategy_name", "strategyName", "strategy"))
    symbol = _as_str(_pick(raw, "symbol", "pair", "ticker", "market"))
    exchange = _as_str(_pick(raw, "exchange", "venue"))
    market_type = _normalize_market_type(_pick(raw, "market_type", "marketType"))
    leverage = _as_float(_pick(raw, "leverage"))
    side_raw = _pick(raw, "side", "direction", "action", "position_side")
    side = _normalize_side(side_raw)
    entry = _as_float(
        _pick(raw, "entry", "entry_price", "entryPrice", "reference_entry", "price")
    )
    entry_zone = _parse_entry_zone(raw)
    entries = _parse_entries(raw)
    sl = _as_float(_pick(raw, "sl", "stop", "stop_loss", "stopLoss", "sl_price", "stop_price"))
    tps = _parse_tps(raw)
    timeframe = _as_str(
        _pick(raw, "timeframe", "timeframe_primary", "timeframePrimary", "tf", "interval")
    )
    score = _as_float(_pick(raw, "score", "quality", "confidence", "rating"))
    status_raw = _pick(raw, "status", "state", "signal_status")
    status = _normalize_status(status_raw, raw=raw)
    channel = _normalize_channel(_pick(raw, "channel"))
    created_at = _parse_dt(_pick(raw, "created_at", "createdAt", "opened_at", "timestamp", "ts"))
    updated_at = _parse_dt(_pick(raw, "updated_at", "updatedAt", "modified_at"))
    expires_at = _parse_dt(_pick(raw, "expires_at", "expiresAt", "expiry", "valid_until"))
    closed_at = _parse_dt(_pick(raw, "closed_at", "closedAt"))
    close_reason = _as_str(
        _pick(raw, "close_reason", "closeReason", "exit_reason", "lifecycle_status", "reason")
    )
    close_price = _as_float(_pick(raw, "close_price", "closePrice", "exit_price", "exitPrice"))
    # Documented contract also exposes tp_hits / remaining_size / realized_r.
    # Store via raw + optional site_stats flatten; do not invent missing values.
    site_stats = _parse_site_stats(raw)
    for contract_key in ("tp_hits", "remaining_size", "realized_r"):
        if contract_key in raw and raw[contract_key] is not None:
            site_stats = dict(site_stats or {})
            site_stats.setdefault(contract_key, raw[contract_key])

    if side is None:
        inferred = _infer_side_from_levels(entry, sl)
        if inferred is not None:
            side = inferred
            logger.warning(
                "Inferred side=%s for signal %s from entry=%s sl=%s (API side=%r)",
                side,
                signal_id,
                entry,
                sl,
                side_raw,
            )
        elif entry is not None and sl is not None and entry == sl:
            logger.warning(
                "Ambiguous side for signal %s: entry==sl (%s); leaving side unknown",
                signal_id,
                entry,
            )
        else:
            logger.warning(
                "Unknown side for signal %s (API side=%r); cannot infer without entry/sl",
                signal_id,
                side_raw,
            )

    return NormalizedSignal(
        id=signal_id,
        strategy_id=strategy_id,
        strategy_name=strategy_name,
        symbol=symbol,
        exchange=exchange,
        market_type=market_type,
        leverage=leverage,
        side=side,
        entry=entry,
        entry_zone=entry_zone,
        entries=entries,
        sl=sl,
        initial_sl=_parse_initial_sl(raw),
        sl_updated_at=_parse_dt(_pick(raw, "sl_updated_at", "slUpdatedAt")),
        account_risk_pct=_parse_account_risk_pct(raw),
        risk_pct=_as_float(_pick(raw, "risk_pct", "riskPct")),
        tps=tps,
        timeframe=timeframe,
        score=score,
        status=status,
        channel=channel,
        created_at=created_at,
        updated_at=updated_at,
        expires_at=expires_at,
        closed_at=closed_at,
        close_reason=close_reason,
        close_price=close_price,
        site_stats=site_stats,
        raw=dict(raw),
    )


def extract_signal_items(payload: Any) -> list[dict[str, Any]]:
    """Tolerate list or wrapped envelopes from v2 / legacy response shapes."""
    return parse_signal_list_payload(payload).raw_items


def parse_signal_list_payload(payload: Any) -> SignalListPage:
    """Parse GET /ext/signals body into a cursor page.

    v2: ``{items, next_cursor, has_more, server_time}``.
    Legacy: ``{ok, items, total, ...}``, bare list, or single signal object.
    Legacy envelopes without cursor metadata are treated as complete (``has_more=False``).
    """
    empty = SignalListPage()
    if payload is None:
        return empty

    if isinstance(payload, list):
        raw_items = [item for item in payload if isinstance(item, dict)]
        signals = [s for s in (normalize_signal(i) for i in raw_items) if s is not None]
        return SignalListPage(items=signals, raw_items=raw_items, has_more=False)

    if not isinstance(payload, dict):
        return empty

    found_items: list[dict[str, Any]] | None = None
    for key in ("items", "signals", "data", "results", "rows"):
        value = payload.get(key)
        if isinstance(value, list):
            found_items = [item for item in value if isinstance(item, dict)]
            break
    if found_items is None:
        if any(k in payload for k in ("id", "signal_id", "signalId", "uuid")):
            found_items = [payload]
        else:
            found_items = []
    raw_items = found_items

    next_cursor = _as_str(payload.get("next_cursor") or payload.get("nextCursor"))
    server_time = _as_str(payload.get("server_time") or payload.get("serverTime"))

    if "has_more" in payload or "hasMore" in payload:
        has_more = bool(payload.get("has_more", payload.get("hasMore")))
    elif next_cursor:
        # Cursor present without explicit flag ⇒ assume another page.
        has_more = True
    else:
        has_more = False

    signals = [s for s in (normalize_signal(i) for i in raw_items) if s is not None]
    return SignalListPage(
        items=signals,
        next_cursor=next_cursor,
        has_more=has_more,
        server_time=server_time,
        raw_items=raw_items,
    )
