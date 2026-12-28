"""Normalized signal models and tolerant mapper (API v2 + legacy fallback)."""

from __future__ import annotations

import hashlib
import json
import logging
import math
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger(__name__)

SignalStatus = Literal["open", "partial", "closed", "cancelled", "expired", "unknown"]
SignalSide = Literal["long", "short"]
SignalChannel = Literal["live", "paper"]
MarketType = Literal["spot", "usdt_swap"]
RiskLevel = Literal["low", "medium", "high"]


class TakeProfitLevel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    price: float
    portion: float | None = None
    id: str | None = None
    hit_at: datetime | None = None
    active: bool | None = None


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
    # Futures adaptive sizing published by MyTraderBot /ext/signals.
    leverage_mode: str | None = None  # adaptive | fixed
    adaptive_sizing: bool | None = None
    suggested_leverage: float | None = None
    min_liq_distance_pct: float | None = None
    liq_distance_pct: float | None = None
    futures_sizing: dict[str, Any] | None = None
    futures_block_reason: str | None = None
    funding_rate: float | None = None
    side: SignalSide | None = None
    entry: float | None = None
    entry_zone: EntryZone | None = None
    entries: list[float] | None = None
    sl: float | None = None
    # Stop at entry time. ``sl`` is the *current* stop and may move to break-even;
    # ``initial_sl`` always stays the original risk stop (sizing / pre-trade use this).
    initial_sl: float | None = None
    sl_updated_at: datetime | None = None
    # True once MTB has moved the working stop to break-even (``sl`` then differs from
    # ``initial_sl``). Absent / false on legacy_single_tp feeds that never BE-move.
    stop_moved_to_be: bool | None = None
    # Percent of ACCOUNT to risk on this trade (per strategy, resolved by MyTraderBot).
    # NOT the payload's ``risk_pct``, which is the stop distance in %.
    account_risk_pct: float | None = None
    # Same as account_risk_pct but as a fraction (0.75% → 0.0075). Null if pct missing.
    account_risk_frac: float | None = None
    # Stop distance in % (canonical ``risk_pct``). Never confuse with account_risk_pct.
    risk_pct: float | None = None
    # % of equity notional that matches account risk at this stop distance; sizing cap only.
    position_notional_pct: float | None = None
    initial_margin_pct: float | None = None
    # Quality/confluence 0–100 at issuance; queue priority only — never a size multiplier.
    rank: int | None = None
    planned_rr: float | None = None
    risk_level: RiskLevel | None = None
    tps: list[TakeProfitLevel] = Field(default_factory=list)
    timeframe: str | None = None
    score: float | None = None
    status: SignalStatus = "unknown"
    channel: SignalChannel | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    expires_at: datetime | None = None
    # Studio / lifecycle entry window. Worker prefers this over ``expires_at``.
    entry_expires_at: datetime | None = None
    filled_at: datetime | None = None
    closed_at: datetime | None = None
    close_reason: str | None = None
    close_price: float | None = None
    tp_hits: int | None = None
    remaining_size: float | None = None
    revision: int | None = None
    realized_r: float | None = None
    tp_management_mode: str | None = None
    site_stats: dict[str, Any] | None = None
    raw: dict[str, Any] = Field(default_factory=dict)

    def raw_hash(self) -> str:
        """Hash of the *material* payload (levels, side, status, ...).

        MyTraderBot bumps ``updated_at`` (and re-ranks / re-computes sizing hints)
        on every poll; hashing those made the same signal look new each cycle and
        re-queued it forever. Only a meaningful change produces a new hash.
        """
        return material_hash(self.raw)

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


# Fields the site refreshes without the trade changing (observed on the live API:
# ``updated_at`` on every poll; rank / sizing hints occasionally).
VOLATILE_RAW_KEYS = frozenset(
    {
        "updated_at",
        "updatedAt",
        "server_time",
        "serverTime",
        "rank",
        "planned_rr",
        "risk_level",
        "account_risk_frac",
        "position_notional_pct",
        "initial_margin_pct",
        "stats",
        "site_stats",
        "siteStats",
        "performance",
        "strategy_stats",
    }
)

# Meaningful fields for change detection. ``sl`` / ``initial_sl`` / ``sl_updated_at``
# are material so a real BE stop change routes to handle_move_stop once.
# ``stop_moved_to_be`` is intentionally excluded: MTB can flip the flag before
# ``sl`` / ``sl_updated_at`` move (flag-only window must not emit SignalUpdated).
# Pure ``updated_at`` bumps stay excluded (volatile).
_MATERIAL_SCALAR_KEYS = (
    ("id", "signal_id", "signalId"),
    ("status", "state", "signal_status"),
    ("side", "direction"),
    ("symbol", "pair", "ticker"),
    ("entry", "entry_price", "entryPrice"),
    ("sl", "stop", "stop_loss", "stopLoss"),
    ("initial_sl", "initialSl"),
    ("sl_updated_at", "slUpdatedAt"),
    ("close_reason", "closeReason", "exit_reason"),
    ("close_price", "closePrice", "exit_price"),
    ("tp_hits", "tpHits"),
    ("remaining_size", "remainingSize"),
    ("realized_r", "realizedR"),
    ("tp_management_mode", "tpManagementMode"),
    ("tp", "take_profit", "takeProfit"),
    ("tp1",),
    ("tp2",),
    ("tp3",),
)


def _material_tp_item(item: Any) -> Any:
    if not isinstance(item, dict):
        return item
    out: dict[str, Any] = {}
    for key in ("id", "price", "portion", "hit_at", "hitAt", "active"):
        if key in item and item[key] is not None:
            out[key] = item[key]
    return out


def material_payload(raw: dict[str, Any]) -> dict[str, Any]:
    """Build the meaningful subset used for change detection."""
    raw = raw or {}
    out: dict[str, Any] = {}
    for aliases in _MATERIAL_SCALAR_KEYS:
        for key in aliases:
            if key in raw and raw[key] is not None and raw[key] != "":
                out[aliases[0]] = raw[key]
                break
    for key in ("tps", "take_profits", "takeProfits", "targets", "tp_list"):
        value = raw.get(key)
        if isinstance(value, list):
            out["tps"] = [_material_tp_item(item) for item in value]
            break
    return out


def entry_deadline(signal: NormalizedSignal) -> datetime | None:
    """When a resting entry may be cancelled: ``entry_expires_at``, else ``expires_at``."""
    return signal.entry_expires_at or signal.expires_at


def material_hash(raw: dict[str, Any]) -> str:
    """Content hash over meaningful fields only (excludes ``updated_at`` etc.)."""
    return hash_raw(material_payload(raw))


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


def _parse_optional_bool(value: Any) -> bool | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("true", "1", "yes", "y", "on"):
        return True
    if text in ("false", "0", "no", "n", "off"):
        return False
    return None


def _tp_from_item(item: Any, default_id: str | None = None) -> TakeProfitLevel | None:
    if isinstance(item, dict):
        price = _as_float(_pick(item, "price", "tp", "target", "value", "take_profit"))
        if price is None:
            return None
        portion = _as_float(_pick(item, "portion", "pct", "percent", "weight", "size"))
        tp_id = _as_str(_pick(item, "id", "tp_id", "name")) or default_id
        hit_at = _parse_dt(_pick(item, "hit_at", "hitAt"))
        active = _parse_optional_bool(_pick(item, "active", "is_active", "isActive"))
        return TakeProfitLevel(
            price=price, portion=portion, id=tp_id, hit_at=hit_at, active=active
        )
    price = _as_float(item)
    if price is None:
        return None
    return TakeProfitLevel(price=price, id=default_id)


def _parse_tp_management_mode(raw: dict[str, Any]) -> str | None:
    value = _pick(raw, "tp_management_mode", "tpManagementMode", "tp_mode", "tpMode")
    if value is None or value == "":
        return None
    text = str(value).strip().lower()
    return text or None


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


def _parse_account_risk_frac_value(value: Any) -> float | None:
    """Accept finite fractions strictly between 0 and 1 (not percentage points as frac)."""
    frac = _as_float(value)
    if frac is None or not math.isfinite(frac) or frac <= 0 or frac >= 1:
        return None
    # Reject values that look like percentage points stored in the frac field (e.g. 0.75 → 75%).
    if frac >= 0.1:
        return None
    return frac


def _account_risk_pct_frac_agree(pct: float, frac: float) -> bool:
    expected_pct = frac * 100.0
    tol = max(1e-6, abs(expected_pct) * 1e-4, abs(pct) * 1e-4)
    return abs(pct - expected_pct) <= tol


def _parse_account_risk_fields(
    raw: dict[str, Any],
) -> tuple[float | None, float | None]:
    """Parse account_risk_pct / account_risk_frac with cross-check (fail closed if both disagree)."""
    pct = _as_float(_pick(raw, "account_risk_pct", "accountRiskPct"))
    frac = _parse_account_risk_frac_value(_pick(raw, "account_risk_frac", "accountRiskFrac"))
    pct_ok = pct is not None and math.isfinite(pct) and pct > 0
    if pct_ok and frac is not None:
        if _account_risk_pct_frac_agree(pct, frac):
            return pct, frac
        return None, None
    if frac is not None:
        return frac * 100.0, frac
    if pct_ok:
        # Incoming frac >= 0.1 is rejected as a unit error, but a derived fraction
        # from a valid pct (e.g. 15% → 0.15) is honest and must be kept when < 1.
        derived = pct / 100.0
        frac_out = derived if math.isfinite(derived) and 0 < derived < 1 else None
        return pct, frac_out
    return None, None


def _parse_position_notional_pct(raw: dict[str, Any]) -> float | None:
    value = _as_float(_pick(raw, "position_notional_pct", "positionNotionalPct"))
    if value is None or not math.isfinite(value) or value <= 0:
        return None
    return value


def _parse_initial_margin_pct(raw: dict[str, Any]) -> float | None:
    value = _as_float(_pick(raw, "initial_margin_pct", "initialMarginPct"))
    if value is None or not math.isfinite(value) or value <= 0:
        return None
    return value


def _parse_rank(raw: dict[str, Any]) -> int | None:
    value = _pick(raw, "rank", "signal_rank", "signalRank")
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, float):
        if not math.isfinite(value) or value != int(value):
            return None
        value = int(value)
    elif not isinstance(value, int):
        f = _as_float(value)
        if f is None or not math.isfinite(f) or f != int(f):
            return None
        value = int(f)
    if 0 <= value <= 100:
        return value
    return None


def _parse_planned_rr(raw: dict[str, Any]) -> float | None:
    value = _as_float(_pick(raw, "planned_rr", "plannedRr", "plannedRR"))
    if value is None or not math.isfinite(value):
        return None
    return value


def _parse_risk_level(raw: dict[str, Any]) -> RiskLevel | None:
    value = _pick(raw, "risk_level", "riskLevel")
    if value is None or value == "":
        return None
    text = str(value).strip().lower()
    if text in ("low", "medium", "high"):
        return text  # type: ignore[return-value]
    return None


def sort_signals_for_processing(signals: list[NormalizedSignal]) -> list[NormalizedSignal]:
    """Closes/cancels/expired first (free slots), then opens by rank desc (null last, stable)."""

    def key(pair: tuple[int, NormalizedSignal]) -> tuple[int, int, int]:
        idx, sig = pair
        if sig.status in ("closed", "cancelled", "expired"):
            return (0, 0, idx)
        if sig.rank is None:
            return (1, 1, idx)
        return (1, -sig.rank, idx)

    indexed = list(enumerate(signals))
    indexed.sort(key=key)
    return [sig for _, sig in indexed]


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
    leverage_mode_raw = _pick(raw, "leverage_mode", "leverageMode")
    leverage_mode = str(leverage_mode_raw).strip().lower() if leverage_mode_raw not in (None, "") else None
    adaptive_raw = _pick(raw, "adaptive_sizing", "adaptiveSizing", "adaptive")
    adaptive_sizing = None
    if isinstance(adaptive_raw, bool):
        adaptive_sizing = adaptive_raw
    elif adaptive_raw is not None:
        adaptive_sizing = str(adaptive_raw).strip().lower() in ("1", "true", "yes", "on")
    suggested_leverage = _as_float(_pick(raw, "suggested_leverage", "suggestedLeverage"))
    min_liq_distance_pct = _as_float(_pick(raw, "min_liq_distance_pct", "minLiqDistancePct"))
    liq_distance_pct = _as_float(_pick(raw, "liq_distance_pct", "liqDistancePct", "liq_pct"))
    fs_raw = _pick(raw, "futures_sizing", "futuresSizing")
    futures_sizing = fs_raw if isinstance(fs_raw, dict) else None
    if futures_sizing:
        if suggested_leverage is None:
            suggested_leverage = _as_float(
                futures_sizing.get("suggested_leverage") or futures_sizing.get("leverage")
            )
        if min_liq_distance_pct is None:
            min_liq_distance_pct = _as_float(futures_sizing.get("min_liq_distance_pct"))
        if adaptive_sizing is None and futures_sizing.get("adaptive") is not None:
            adaptive_sizing = bool(futures_sizing.get("adaptive"))
        if leverage_mode is None:
            leverage_mode = "adaptive" if adaptive_sizing else "fixed"
    block_raw = _pick(raw, "futures_block_reason", "futuresBlockReason")
    futures_block_reason = str(block_raw).strip() if block_raw not in (None, "") else None
    funding_rate = _as_float(_pick(raw, "funding_rate", "fundingRate"))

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
    entry_expires_at = _parse_dt(
        _pick(
            raw,
            "entry_expires_at",
            "entryExpiresAt",
            "entry_expiration",
            "entryExpiration",
        )
    )
    filled_at = _parse_dt(_pick(raw, "filled_at", "filledAt", "entry_filled_at"))
    closed_at = _parse_dt(_pick(raw, "closed_at", "closedAt"))
    close_reason = _as_str(
        _pick(raw, "close_reason", "closeReason", "exit_reason", "lifecycle_status", "reason")
    )
    close_price = _as_float(_pick(raw, "close_price", "closePrice", "exit_price", "exitPrice"))
    tp_hits_raw = _pick(raw, "tp_hits", "tpHits")
    tp_hits: int | None = None
    if tp_hits_raw is not None and tp_hits_raw != "":
        try:
            tp_hits = int(float(tp_hits_raw))
        except (TypeError, ValueError):
            tp_hits = None
    remaining_size = _as_float(_pick(raw, "remaining_size", "remainingSize"))
    revision_raw = _pick(raw, "revision", "version", "rev")
    revision: int | None = None
    if revision_raw is not None and revision_raw != "":
        try:
            revision = int(revision_raw)
        except (TypeError, ValueError):
            revision = None
    realized_r = _as_float(_pick(raw, "realized_r", "realizedR"))
    tp_management_mode = _parse_tp_management_mode(raw)
    # Documented contract also exposes tp_hits / remaining_size / realized_r.
    # Store via raw + optional site_stats flatten; do not invent missing values.
    site_stats = _parse_site_stats(raw)
    for contract_key, value in (
        ("tp_hits", tp_hits),
        ("remaining_size", remaining_size),
        ("realized_r", realized_r),
    ):
        if value is not None:
            site_stats = dict(site_stats or {})
            site_stats.setdefault(contract_key, value)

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

    account_risk_pct, account_risk_frac = _parse_account_risk_fields(raw)

    return NormalizedSignal(
        id=signal_id,
        strategy_id=strategy_id,
        strategy_name=strategy_name,
        symbol=symbol,
        exchange=exchange,
        market_type=market_type,
        leverage=leverage,
        leverage_mode=leverage_mode,
        adaptive_sizing=adaptive_sizing,
        suggested_leverage=suggested_leverage,
        min_liq_distance_pct=min_liq_distance_pct,
        liq_distance_pct=liq_distance_pct,
        futures_sizing=futures_sizing,
        futures_block_reason=futures_block_reason,
        funding_rate=funding_rate,
        side=side,
        entry=entry,
        entry_zone=entry_zone,
        entries=entries,
        sl=sl,
        initial_sl=_parse_initial_sl(raw),
        sl_updated_at=_parse_dt(_pick(raw, "sl_updated_at", "slUpdatedAt")),
        stop_moved_to_be=_parse_optional_bool(
            _pick(raw, "stop_moved_to_be", "stopMovedToBe")
        ),
        account_risk_pct=account_risk_pct,
        account_risk_frac=account_risk_frac,
        risk_pct=_as_float(_pick(raw, "risk_pct", "riskPct")),
        position_notional_pct=_parse_position_notional_pct(raw),
        initial_margin_pct=_parse_initial_margin_pct(raw),
        rank=_parse_rank(raw),
        planned_rr=_parse_planned_rr(raw),
        risk_level=_parse_risk_level(raw),
        tps=tps,
        timeframe=timeframe,
        score=score,
        status=status,
        channel=channel,
        created_at=created_at,
        updated_at=updated_at,
        expires_at=expires_at,
        entry_expires_at=entry_expires_at,
        filled_at=filled_at,
        closed_at=closed_at,
        close_reason=close_reason,
        close_price=close_price,
        tp_hits=tp_hits,
        remaining_size=remaining_size,
        revision=revision,
        realized_r=realized_r,
        tp_management_mode=tp_management_mode,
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
