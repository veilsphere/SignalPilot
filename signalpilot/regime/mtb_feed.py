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


def _normalize_regime_payload(payload: dict[str, Any]) -> dict[str, Any]:
    inner = payload.get("regime") if isinstance(payload.get("regime"), dict) else payload
    return {
        "state": inner.get("state") or inner.get("regime") or payload.get("state"),
        "expires_at": inner.get("expires_at") or inner.get("expiresAt"),
        "revision": inner.get("revision"),
        "confidence": inner.get("confidence"),
        "source": inner.get("source") or "mtb_api",
    }