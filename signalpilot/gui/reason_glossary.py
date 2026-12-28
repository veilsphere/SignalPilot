"""Human-readable localized glossary for machine reason/status codes (A13)."""

from __future__ import annotations

from signalpilot.gui.i18n import t

_REASON_KEYS: dict[str, str] = {
    "worker_stopped": "operator_entries_reason_worker_stopped",
    "stop_all": "operator_entries_reason_stop_all",
    "killed": "operator_entries_reason_killed",
    "regime_block": "operator_entries_reason_regime",
    "awaiting_reconcile": "operator_entries_reason_reconcile",
    "max_portfolio_risk_pct": "risk_reason_portfolio_cap",
    "max_total_open_risk": "risk_reason_portfolio_cap",
    "below_min_risk": "risk_reason_below_min",
    "below_min_lot": "risk_reason_below_min",
    "below_min_amount": "risk_reason_below_min",
    "below_min_size": "risk_reason_below_min",
    "below_min_cost": "risk_reason_below_min",
    "unverified_equity": "risk_reason_equity_unverified",
    "stale_equity": "risk_reason_equity_unverified",
    "invalid_equity": "risk_reason_equity_unverified",
    "margin_exceeds_equity": "risk_reason_margin",
    "insufficient_available_margin": "risk_reason_margin",
    "insufficient_free_margin": "risk_reason_margin",
    "entry_expired": "reason_entry_expired",
    "duplicate_signal": "reason_duplicate_signal",
    "exchange_unavailable": "reason_exchange_unavailable",
}

_ENGLISH_FALLBACKS: dict[str, str] = {
    "risk_reason_portfolio_cap": "Portfolio open-risk cap reached",
    "risk_reason_below_min": "Order size below exchange minimum",
    "risk_reason_equity_unverified": "Account equity unverified or stale",
    "risk_reason_margin": "Insufficient available margin",
    "reason_entry_expired": "Entry order expired before fill",
    "reason_duplicate_signal": "Duplicate signal already processed",
    "reason_exchange_unavailable": "Exchange connection unavailable",
    "reason_unknown": "Unrecognized status code",
}


def reason_label(code: str | None, lang: str = "en") -> str:
    """Return a human-readable label for a machine reason code with safe unknown fallback."""
    raw = (code or "").strip()
    if not raw or raw == "—":
        return "—"
    key = _REASON_KEYS.get(raw.lower())
    if key:
        translated = t(key, lang)
        if translated and translated != key:
            return translated
        if key in _ENGLISH_FALLBACKS:
            return _ENGLISH_FALLBACKS[key]
    fallback_title = t("reason_unknown", lang)
    if not fallback_title or fallback_title == "reason_unknown":
        fallback_title = _ENGLISH_FALLBACKS["reason_unknown"]
    return f"{fallback_title} ({raw})"
