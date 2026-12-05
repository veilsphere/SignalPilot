"""Metadata-only signal filters. Never use market data or indicators."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from signalpilot.config import Mode, SignalsFilterConfig
from signalpilot.risk.mtb_status import mtb_guardian_blocked
from signalpilot.risk.settings import normalize_strategy_key
from signalpilot.signals.models import NormalizedSignal
from signalpilot.signals.symbol_denylist import denied_symbol_reason

# Operator modes that accept MyTraderBot paper-channel signals when drop flag is on.
_ACCEPTS_SITE_PAPER_CHANNELS = frozenset({Mode.paper, Mode.backtest, Mode.shadow})


@dataclass(frozen=True)
class FilterResult:
    accepted: bool
    reason: str | None = None


def _site_stat(stats: dict[str, Any] | None, *keys: str) -> Any:
    if not stats:
        return None
    for key in keys:
        if key in stats and stats[key] is not None:
            return stats[key]
    # Case-insensitive fallback
    lower = {str(k).lower(): v for k, v in stats.items()}
    for key in keys:
        if key.lower() in lower and lower[key.lower()] is not None:
            return lower[key.lower()]
    return None


def _as_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _is_site_paper(signal: NormalizedSignal) -> bool:
    """True when the site marks this row as paper-only (not inactive)."""
    if signal.channel == "paper":
        return True
    raw = signal.raw or {}
    channel = str(raw.get("channel") or "").strip().lower()
    if channel == "paper":
        return True
    source = str(raw.get("source") or "").strip().lower()
    if source and "paper" in source and "inactive" not in source:
        return True
    for key in ("paper", "is_paper", "isPaper"):
        if key in raw and raw[key] is True:
            return True
    return False


def _is_inactive(signal: NormalizedSignal) -> bool:
    """True when the site marks the signal inactive / disabled."""
    raw = signal.raw or {}
    source = str(raw.get("source") or "").strip().lower()
    if source and ("inactive" in source or source.endswith("_inactive")):
        return True
    for key in ("active", "is_active", "isActive"):
        if key in raw and raw[key] is False:
            return True
    for key in ("inactive", "is_inactive", "isInactive"):
        if key in raw and raw[key] is True:
            return True
    status_text = str(raw.get("status") or "")
    if "غیرفعال" in status_text or "غيرفعال" in status_text:
        return True
    return False


def _follow_api_enabled(config: Any) -> bool:
    """True when T-38 follow-API mode (or an equivalent flag) is on."""
    return bool(getattr(config, "follow_api", False) or getattr(config, "follow_api_mode", False))


def _strategy_filter_reason(signal: NormalizedSignal, config: SignalsFilterConfig) -> str | None:
    """Allow / deny / allowlist — always binding, including under follow_api."""
    sid_raw = signal.strategy_id
    sid = normalize_strategy_key(sid_raw) if sid_raw is not None else None
    if config.strategy_allow:
        allowed = {normalize_strategy_key(x) for x in config.strategy_allow}
        if sid is None or sid not in allowed:
            return "strategy_not_allowed"
    if config.strategy_deny:
        denied = {normalize_strategy_key(x) for x in config.strategy_deny}
        if sid is not None and sid in denied:
            return "strategy_denied"
    if config.strategy_ids:
        allowed_ids = {normalize_strategy_key(x) for x in config.strategy_ids}
        if sid is None or sid not in allowed_ids:
            return "strategy_id_not_allowed"
    return None


def apply_filters(
    signal: NormalizedSignal,
    config: SignalsFilterConfig,
    *,
    now: datetime | None = None,
    operator_mode: Mode | str | None = Mode.live,
) -> FilterResult:
    """Return whether a signal passes metadata filters.

    Score / site-stat gates apply only when the field is present on the signal.
    Missing ``created_at`` skips the age filter (first-seen handling is elsewhere).

    The operator symbol denylist is a targeted block and always runs first,
    including when follow-API mode skips the other local filters.
    """
    mode = Mode(operator_mode) if isinstance(operator_mode, str) else (operator_mode or Mode.live)
    blocked = denied_symbol_reason(signal.symbol, config.symbol_deny)
    if blocked:
        return FilterResult(False, blocked)
    # Follow-the-API still obeys paper/inactive labels (API obedience, not a local extra gate).
    if config.drop_paper_or_inactive or _follow_api_enabled(config):
        if _is_inactive(signal):
            # Distinct from paper-channel so the dashboard does not look "disabled".
            return FilterResult(False, "signal_inactive")
        if mode not in _ACCEPTS_SITE_PAPER_CHANNELS and _is_site_paper(signal):
            return FilterResult(False, "site_paper")

    # Capital / strategy gates stay binding under follow_api (defense-in-depth vs MTB storms).
    strategy_block = _strategy_filter_reason(signal, config)
    if strategy_block:
        return FilterResult(False, strategy_block)
    guardian_block = mtb_guardian_blocked(
        channel=str(signal.channel) if signal.channel else None,
        status=str(signal.status) if signal.status else None,
        raw=signal.raw,
    )
    if guardian_block:
        return FilterResult(False, guardian_block)

    if _follow_api_enabled(config):
        # Bypass soft local metadata filters (score, age, require SL/TP).
        # Symbol denylist, strategy allow/deny/ids, and MTB Guardian still apply.
        return FilterResult(accepted=True)

    if config.require_known_side and signal.side is None:
        return FilterResult(False, "side_unknown")

    if config.symbol_allow and signal.symbol not in config.symbol_allow:
        return FilterResult(False, "symbol_not_allowed")

    if signal.side is not None and signal.side not in config.side_allow:
        return FilterResult(False, "side_not_allowed")

    if config.min_score is not None:
        if signal.score is None:
            pass  # field absent ⇒ filter not applied
        elif signal.score < config.min_score:
            return FilterResult(False, "score_below_min")

    if config.min_site_win_rate is not None:
        wr = _as_float(
            _site_stat(
                signal.site_stats,
                "win_rate",
                "winRate",
                "strategy_win_rate",
            )
        )
        if wr is not None and wr < config.min_site_win_rate:
            return FilterResult(False, "site_win_rate_below_min")

    if config.min_site_trades is not None:
        trades = _as_int(
            _site_stat(
                signal.site_stats,
                "trades",
                "trade_count",
                "closed_trades",
                "strategy_closed_trades",
            )
        )
        if trades is not None and trades < config.min_site_trades:
            return FilterResult(False, "site_trades_below_min")

    if config.min_site_profit_factor is not None:
        pf = _as_float(
            _site_stat(
                signal.site_stats,
                "profit_factor",
                "profitFactor",
                "strategy_profit_factor",
            )
        )
        if pf is not None and pf < config.min_site_profit_factor:
            return FilterResult(False, "site_profit_factor_below_min")

    if config.require_sl and signal.sl is None:
        return FilterResult(False, "missing_sl")

    if config.require_at_least_one_tp and not signal.tps:
        return FilterResult(False, "missing_tp")

    if config.max_age_seconds > 0 and signal.created_at is not None:
        current = now or datetime.now(UTC)
        created = signal.created_at
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        age = (current - created).total_seconds()
        if age > config.max_age_seconds:
            return FilterResult(False, "too_old")

    return FilterResult(accepted=True)
