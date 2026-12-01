"""Ingest market regime from MyTraderBot subscriber API when available."""

from __future__ import annotations

import logging
import sqlite3
from typing import TYPE_CHECKING, Any

from signalpilot.regime.consumer import MarketRegimeConsumer

if TYPE_CHECKING:
    from signalpilot.signals.client import MtbClient

logger = logging.getLogger(__name__)


def poll_mtb_regime(conn: sqlite3.Connection, client: MtbClient) -> bool:
    """Fetch `/ext/market-regime` and persist. Returns True when ingested."""
    payload = client.get_market_regime()
    if not payload:
        return False
    consumer = MarketRegimeConsumer(conn)
    state = consumer.ingest(_normalize_regime_payload(payload))
    logger.info("regime ingested from MTB state=%s", state.value)
    return True


def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _first(inner: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if inner.get(key) is not None:
            return inner.get(key)
    return None


def _normalize_regime_payload(payload: dict[str, Any]) -> dict[str, Any]:
    inner = payload.get("regime") if isinstance(payload.get("regime"), dict) else payload
    return {
        "state": inner.get("state") or inner.get("regime") or payload.get("state"),
        "expires_at": _first(inner, "expires_at", "expiresAt"),
        "revision": inner.get("revision"),
        "confidence": inner.get("confidence"),
        "source": inner.get("source") or "mtb_api",
        "label_v1": _optional_text(_first(inner, "label_v1", "labelV1")),
        "macro_state": _optional_text(_first(inner, "macro_state", "macroState")),
        "breadth_state": _optional_text(_first(inner, "breadth_state", "breadthState")),
        "highvol_dir": _optional_text(_first(inner, "highvol_dir", "highvolDir")),
        "candle_close_time": _optional_text(_first(inner, "candle_close_time", "candleCloseTime")),
        "as_of": _optional_text(_first(inner, "as_of", "asOf")),
    }
