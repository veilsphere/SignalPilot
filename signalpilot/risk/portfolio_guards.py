"""Portfolio-level entry guards (fail-closed). Binding even when follow_api is on.

Caps concurrency, per-strategy exposure, entry rate, correlated alts, SL distance,
daily loss pause, drawdown kill, and losing-streak brake. Strategy allow/deny lives
in ``signals.filters``; this module covers account/book geometry after filters pass.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from signalpilot.config import RiskConfig, SafetyConfig
from signalpilot.risk.mtb_status import mtb_guardian_blocked as _mtb_guardian_blocked
from signalpilot.risk.settings import normalize_strategy_key
from signalpilot.signals.models import NormalizedSignal

logger = logging.getLogger(__name__)

# Symbols treated as majors (not "alts" for the correlation cluster cap).
_MAJORS = frozenset({"BTC", "ETH", "BTCUSDT", "ETHUSDT", "BTC/USDT", "ETH/USDT"})

# Explicit high-beta / correlated alt clusters (base asset → cluster id).
# Unknown alts fall into the shared ``alt_beta`` bucket so a market-wide dump
# cannot open unlimited unrelated names at once.
_CLUSTER_BY_BASE: dict[str, str] = {
    "SOL": "l1_smart",
    "AVAX": "l1_smart",
    "NEAR": "l1_smart",
    "SUI": "l1_smart",
    "APT": "l1_smart",
    "INJ": "l1_smart",
    "SEI": "l1_smart",
    "TIA": "l1_smart",
    "OP": "l2_eth",
    "ARB": "l2_eth",
    "STRK": "l2_eth",
    "IMX": "l2_eth",
    "MATIC": "l2_eth",
    "POL": "l2_eth",
    "AAVE": "defi",
    "UNI": "defi",
    "CRV": "defi",
    "LDO": "defi",
    "MKR": "defi",
    "COMP": "defi",
    "SNX": "defi",
    "DYDX": "defi",
    "DOGE": "meme",
    "PEPE": "meme",
    "WIF": "meme",
    "BONK": "meme",
    "SHIB": "meme",
    "FLOKI": "meme",
    "LINK": "oracle_infra",
    "PYTH": "oracle_infra",
    "GRT": "oracle_infra",
    "FIL": "storage",
    "AR": "storage",
    "RENDER": "ai_compute",
    "FET": "ai_compute",
    "TAO": "ai_compute",
    "WLD": "ai_compute",
    "ICP": "ai_compute",
    "XRP": "payments",
    "XLM": "payments",
    "ADA": "payments",
    "ALGO": "payments",
    "DOT": "payments",
    "ATOM": "payments",
    "QNT": "payments",
    "RUNE": "defi",
    "THETA": "ai_compute",
    "STX": "l2_eth",
    "SKY": "defi",
    "ETHFI": "defi",
}


def base_asset(symbol: str | None) -> str:
    text = str(symbol or "").strip().upper().replace("-", "/")
    if not text:
        return ""
    if "/" in text:
        return text.split("/", 1)[0]
    for quote in ("USDT", "USD", "USDC", "BUSD"):
        if text.endswith(quote) and len(text) > len(quote):
            return text[: -len(quote)]
    return text


def correlation_cluster(symbol: str | None) -> str | None:
    """Return cluster id for an alt, or None for majors / empty."""
    base = base_asset(symbol)
    if not base:
        return None
    sym = str(symbol or "").strip().upper()
    if base in _MAJORS or sym in _MAJORS:
        return None
    return _CLUSTER_BY_BASE.get(base, "alt_beta")


def is_usdt_swap_context(
    signal: NormalizedSignal,
    exchange_market_type: str | None,
) -> bool:
    """True when portfolio / pre-trade should apply futures stop-distance caps."""
    mt = signal.market_type
    if mt == "usdt_swap":
        return True
    if mt == "spot":
        return False
    return str(exchange_market_type or "").strip().lower() == "usdt_swap"


def stop_distance_max_pct(
    risk: RiskConfig,
    safety: SafetyConfig | None,
    signal: NormalizedSignal,
    *,
    exchange_market_type: str | None = None,
) -> float:
    """Binding |entry-stop|/entry cap in %. Spot default 6%; futures up to usdt_swap cap."""
    if is_usdt_swap_context(signal, exchange_market_type):
        if safety is not None:
            return float(safety.stop_distance_max_pct_usdt_swap)
        return float(risk.max_stop_distance_pct_usdt_swap)
    if safety is not None:
        return float(safety.stop_distance_max_pct)
    return float(risk.max_stop_distance_pct)


def stop_distance_pct(signal: NormalizedSignal, entry_ref: float | None = None) -> float | None:
    entry = entry_ref
    if entry is None:
        entry = signal.entry
    if entry is None and signal.entry_zone is not None:
        entry = (signal.entry_zone.low + signal.entry_zone.high) / 2.0
    if entry is None and signal.entries:
        entry = signal.entries[0]
    stop = signal.initial_sl if signal.initial_sl is not None else signal.sl
    if entry is None or stop is None:
        return None
    try:
        entry_f = float(entry)
        stop_f = float(stop)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(entry_f) or not math.isfinite(stop_f) or entry_f <= 0:
        return None
    return abs(entry_f - stop_f) / entry_f * 100.0


def mtb_guardian_blocked(signal: NormalizedSignal) -> str | None:
    """Honor MTB Guardian / channel status when the ext API exposes it."""
    return _mtb_guardian_blocked(
        channel=str(signal.channel) if signal.channel else None,
        status=str(signal.status) if signal.status else None,
        raw=signal.raw,
    )


def next_utc_midnight(now: datetime) -> datetime:
    current = now.astimezone(UTC) if now.tzinfo else now.replace(tzinfo=UTC)
    return datetime(current.year, current.month, current.day, tzinfo=UTC) + timedelta(days=1)


@dataclass
class PortfolioGuardState:
    """Mutable runtime counters persisted by the caller via RiskGuard / manager."""

    day_anchor_iso: str | None = None
    day_start_equity: float | None = None
    day_realized_pnl: float = 0.0
    entries_paused_until: datetime | None = None
    consecutive_sl_losses: int = 0
    recent_entry_times: list[datetime] = field(default_factory=list)

    def ensure_day(self, *, now: datetime, equity: float) -> None:
        day = now.astimezone(UTC).date().isoformat()
        if self.day_anchor_iso != day:
            self.day_anchor_iso = day
            self.day_start_equity = equity if equity > 0 else self.day_start_equity
            self.day_realized_pnl = 0.0
            # Daily-loss pause auto-clears at the new UTC day.
            if (
                self.entries_paused_until is not None
                and self.entries_paused_until <= now.astimezone(UTC)
            ):
                self.entries_paused_until = None


@dataclass(frozen=True)
class OpenBookSnapshot:
    signal_ids: frozenset[str]
    strategy_by_signal: Mapping[str, str | None]
    symbol_by_signal: Mapping[str, str | None]
    entry_times: Sequence[datetime] = ()

    @property
    def open_count(self) -> int:
        return len(self.signal_ids)

    def count_for_strategy(self, strategy_id: str | None) -> int:
        key = normalize_strategy_key(strategy_id) if strategy_id is not None else ""
        if not key:
            return 0
        n = 0
        for sid in self.signal_ids:
            other = self.strategy_by_signal.get(sid)
            if other is not None and normalize_strategy_key(other) == key:
                n += 1
        return n

    def count_for_cluster(self, cluster: str | None) -> int:
        if not cluster:
            return 0
        n = 0
        for sid in self.signal_ids:
            if correlation_cluster(self.symbol_by_signal.get(sid)) == cluster:
                n += 1
        return n


class PortfolioEntryGuard:
    """Fail-closed checks before a new entry is sized / sent."""

    def __init__(
        self,
        risk: RiskConfig,
        safety: SafetyConfig | None = None,
        *,
        exchange_market_type: str = "spot",
        state: PortfolioGuardState | None = None,
    ) -> None:
        self.risk = risk
        self.safety = safety
        self.exchange_market_type = exchange_market_type
        self.state = state or PortfolioGuardState()

    def check(
        self,
        signal: NormalizedSignal,
        *,
        book: OpenBookSnapshot,
        equity: float,
        unrealized_pnl: float = 0.0,
        now: datetime | None = None,
        entry_ref: float | None = None,
        killed: bool = False,
        kill_reason: str | None = None,
    ) -> tuple[bool, str | None]:
        current = now or datetime.now(UTC)
        if current.tzinfo is None:
            current = current.replace(tzinfo=UTC)
        else:
            current = current.astimezone(UTC)

        if killed:
            return False, f"killed:{kill_reason or 'unknown'}"

        self.state.ensure_day(now=current, equity=equity)

        if (
            self.state.entries_paused_until is not None
            and current < self.state.entries_paused_until
        ):
            return False, "entries_paused"

        guardian = mtb_guardian_blocked(signal)
        if guardian:
            return False, guardian

        if book.open_count >= self.risk.max_concurrent_positions:
            return False, "max_concurrent_positions"

        if signal.strategy_id is not None:
            if book.count_for_strategy(signal.strategy_id) >= self.risk.max_positions_per_strategy:
                return False, "max_positions_per_strategy"

        dist = stop_distance_pct(signal, entry_ref=entry_ref)
        max_dist = stop_distance_max_pct(
            self.risk,
            self.safety,
            signal,
            exchange_market_type=self.exchange_market_type,
        )
        if dist is None:
            return False, "missing_sl"
        if dist > max_dist + 1e-12:
            logger.warning(
                "entry blocked signal=%s reason=stop_distance_too_wide dist=%.3f max=%.3f",
                signal.id,
                dist,
                max_dist,
            )
            return False, "stop_distance_too_wide"

        cluster = correlation_cluster(signal.symbol)
        if cluster is not None and book.count_for_cluster(cluster) >= self.risk.max_correlated_alts:
            return False, "max_correlated_alts"

        hour_ago = current - timedelta(hours=1)
        recent = [t for t in self.state.recent_entry_times if t >= hour_ago]
        # Also honor times supplied on the book snapshot (rehydrate / tests).
        recent.extend(t for t in book.entry_times if t >= hour_ago)
        # Deduplicate by timestamp iso.
        uniq = sorted({t.astimezone(UTC) if t.tzinfo else t.replace(tzinfo=UTC) for t in recent})
        if len(uniq) >= self.risk.max_entries_per_hour:
            return False, "max_entries_per_hour"

        start = self.state.day_start_equity
        if start is not None and start > 0:
            day_pnl = self.state.day_realized_pnl + float(unrealized_pnl)
            loss_pct = -day_pnl / start * 100.0
            if day_pnl < 0 and loss_pct >= self.risk.daily_loss_limit_pct - 1e-12:
                self.pause_until(next_utc_midnight(current), reason="daily_loss")
                return False, "daily_loss_limit"

        return True, None

    def record_entry(self, when: datetime | None = None) -> None:
        ts = when or datetime.now(UTC)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        else:
            ts = ts.astimezone(UTC)
        self.state.recent_entry_times.append(ts)
        cutoff = ts - timedelta(hours=2)
        self.state.recent_entry_times = [t for t in self.state.recent_entry_times if t >= cutoff]

    def record_close(
        self, *, via_sl: bool, realized_pnl: float, equity: float, now: datetime | None = None
    ) -> None:
        current = now or datetime.now(UTC)
        if current.tzinfo is None:
            current = current.replace(tzinfo=UTC)
        self.state.ensure_day(now=current, equity=equity)
        self.state.day_realized_pnl += float(realized_pnl)
        if via_sl and realized_pnl < 0:
            self.state.consecutive_sl_losses += 1
            if self.state.consecutive_sl_losses >= self.risk.losing_streak_limit:
                pause_h = float(self.risk.losing_streak_pause_hours)
                self.pause_until(current + timedelta(hours=pause_h), reason="losing_streak")
        else:
            self.state.consecutive_sl_losses = 0

        start = self.state.day_start_equity
        if start is not None and start > 0:
            loss_pct = -self.state.day_realized_pnl / start * 100.0
            if (
                self.state.day_realized_pnl < 0
                and loss_pct >= self.risk.daily_loss_limit_pct - 1e-12
            ):
                self.pause_until(next_utc_midnight(current), reason="daily_loss")

    def pause_until(self, until: datetime, *, reason: str) -> None:
        if until.tzinfo is None:
            until = until.replace(tzinfo=UTC)
        else:
            until = until.astimezone(UTC)
        if self.state.entries_paused_until is None or until > self.state.entries_paused_until:
            self.state.entries_paused_until = until
            logger.error("portfolio entries paused until=%s reason=%s", until.isoformat(), reason)

    def clear_pause(self) -> None:
        self.state.entries_paused_until = None


def replay_dec4_sequence(
    signals: Iterable[NormalizedSignal],
    *,
    risk: RiskConfig,
    safety: SafetyConfig,
    equity: float,
    entry_times: Sequence[datetime] | None = None,
) -> dict[str, object]:
    """Deterministic replay helper used by tests and forensics docs."""
    guard = PortfolioEntryGuard(risk, safety)
    open_ids: list[str] = []
    strategy_by: dict[str, str | None] = {}
    symbol_by: dict[str, str | None] = {}
    accepted: list[str] = []
    rejected: list[tuple[str, str]] = []
    day_pnl = 0.0
    times = list(entry_times or [])
    for i, signal in enumerate(signals):
        when = times[i] if i < len(times) else (signal.created_at or datetime.now(UTC))
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        book = OpenBookSnapshot(
            signal_ids=frozenset(open_ids),
            strategy_by_signal=strategy_by,
            symbol_by_signal=symbol_by,
        )
        ok, reason = guard.check(signal, book=book, equity=equity, now=when, unrealized_pnl=0.0)
        if not ok:
            rejected.append((signal.id, reason or "rejected"))
            continue
        # Simulate immediate full SL at configured stop for accepted trades.
        dist = stop_distance_pct(signal) or 0.0
        risk_pct = float(getattr(signal, "account_risk_pct", None) or 1.0)
        # Cap simulated loss at account risk (sizing targets this).
        loss = equity * (risk_pct / 100.0)
        day_pnl -= loss
        open_ids.append(signal.id)
        strategy_by[signal.id] = signal.strategy_id
        symbol_by[signal.id] = signal.symbol
        accepted.append(signal.id)
        guard.record_entry(when)
        guard.record_close(via_sl=True, realized_pnl=-loss, equity=equity, now=when)
        # Free the slot after SL so concurrency reflects live-then-flat storms.
        open_ids = [sid for sid in open_ids if sid != signal.id]
        strategy_by.pop(signal.id, None)
        symbol_by.pop(signal.id, None)
        # But keep streak/pause/day pnl — that is the point of the replay.
        _ = dist
    loss_pct = -day_pnl / equity * 100.0 if equity > 0 else 0.0
    return {
        "accepted": accepted,
        "rejected": rejected,
        "accepted_count": len(accepted),
        "day_pnl": day_pnl,
        "day_loss_pct": loss_pct,
        "paused_until": guard.state.entries_paused_until,
    }


_SL_VIA_RE = re.compile(r"(?:via|reason)=(?:sl|stop)", re.I)


def close_looks_like_sl(detail: str | None) -> bool:
    text = str(detail or "")
    if _SL_VIA_RE.search(text):
        return True
    return "via=sl" in text.lower() or "reason=sl" in text.lower()
