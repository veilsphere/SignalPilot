"""View model for the market regime page — real stored fields only."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from signalpilot.regime.consumer import RegimeState
from signalpilot.storage.db import PersistedRegime

STATE_ORDER: tuple[RegimeState, ...] = (
    RegimeState.normal,
    RegimeState.caution,
    RegimeState.high_risk,
    RegimeState.crisis,
    RegimeState.unknown,
)


@dataclass(frozen=True)
class RegimeMetaRow:
    key: str
    label_key: str
    value: str
    kind: str  # "text" | "time" | "token"


@dataclass(frozen=True)
class RegimeView:
    stored_state: str
    effective_state: str
    state_slug: str
    title_key: str
    meaning_key: str
    expired: bool
    feed_missing: bool
    metadata: tuple[RegimeMetaRow, ...]
    confidence_display: str | None
    expires_iso: str | None
    received_iso: str | None


def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _parse_iso(value: str | None) -> datetime | None:
    text = _optional_text(value)
    if not text:
        return None
    raw = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def has_ingested_feed(regime: PersistedRegime) -> bool:
    return any(
        (
            _optional_text(regime.source),
            regime.revision is not None,
            regime.confidence is not None,
            _optional_text(regime.expires_at),
            _optional_text(regime.label_v1),
            _optional_text(regime.macro_state),
            _optional_text(regime.breadth_state),
            _optional_text(regime.highvol_dir),
            _optional_text(regime.candle_close_time),
            _optional_text(regime.as_of),
        )
    )


def format_confidence(value: float | None) -> str | None:
    if value is None:
        return None
    number = float(value)
    if 0 <= number <= 1:
        percent = number * 100
        if abs(percent - round(percent)) < 0.05:
            return f"{round(percent):.0f}%"
        return f"{percent:.1f}%"
    if abs(number - round(number)) < 0.05:
        return f"{round(number):.0f}"
    return f"{number:.2f}"


def state_slug(state: str) -> str:
    try:
        return RegimeState(str(state).upper()).name
    except ValueError:
        return RegimeState.unknown.name


def effective_regime_state(
    regime: PersistedRegime, *, now: datetime | None = None
) -> tuple[str, bool, bool]:
    """Return (effective_state, expired, feed_missing)."""
    missing = not has_ingested_feed(regime)
    expires = _parse_iso(regime.expires_at)
    current = now or datetime.now(UTC)
    expired = expires is not None and current >= expires
    if missing and not expired:
        return RegimeState.unknown.value, False, True
    if expired:
        return RegimeState.unknown.value, True, False
    try:
        return RegimeState(str(regime.state).upper()).value, False, missing
    except ValueError:
        return RegimeState.unknown.value, False, missing


def build_regime_view(regime: PersistedRegime, *, now: datetime | None = None) -> RegimeView:
    effective, expired, missing = effective_regime_state(regime, now=now)
    slug = state_slug(effective)
    title_key = "regime_unknown_label" if missing else f"regime_state_{slug}"
    rows: list[RegimeMetaRow] = []

    def add(key: str, label_key: str, value: Any, kind: str = "text") -> None:
        text = _optional_text(value)
        if text is None:
            return
        rows.append(RegimeMetaRow(key=key, label_key=label_key, value=text, kind=kind))

    stored = str(regime.state or "").upper()
    if expired and stored and stored != effective:
        add("stored_state", "regime_stored_state", stored, "token")
    add(
        "expires_at",
        "regime_expires" if expired else "regime_valid_until",
        regime.expires_at,
        "time",
    )
    add("received_at", "regime_received", regime.received_at, "time")
    add("source", "regime_source", regime.source)
    if regime.revision is not None:
        add("revision", "regime_revision", str(regime.revision))
    confidence_display = format_confidence(regime.confidence)
    add("confidence", "regime_confidence", confidence_display)
    add("label_v1", "regime_label_v1", regime.label_v1, "token")
    add("macro_state", "regime_macro_state", regime.macro_state, "token")
    add("breadth_state", "regime_breadth_state", regime.breadth_state, "token")
    add("highvol_dir", "regime_highvol_dir", regime.highvol_dir, "token")
    add("candle_close_time", "regime_candle_close", regime.candle_close_time, "time")
    add("as_of", "regime_as_of", regime.as_of, "time")

    if missing and not expired:
        # A seed row only has received_at; do not present it as a live feed.
        rows = []
        confidence_display = None

    return RegimeView(
        stored_state=stored or RegimeState.unknown.value,
        effective_state=effective,
        state_slug=slug,
        title_key=title_key,
        meaning_key=f"regime_meaning_{slug}",
        expired=expired,
        feed_missing=missing,
        metadata=tuple(rows),
        confidence_display=confidence_display,
        expires_iso=_optional_text(regime.expires_at) if not missing or expired else None,
        received_iso=_optional_text(regime.received_at) if rows else None,
    )
