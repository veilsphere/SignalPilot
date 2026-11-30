"""KuCoin private WebSocket with REST reconcile fallback."""

from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any, Callable

import httpx

logger = logging.getLogger(__name__)


def fetch_private_bullet(
    client: httpx.Client,
    *,
    base_url: str,
    api_key: str,
    api_sign_headers: dict[str, str],
) -> dict[str, Any]:
    """POST /api/v1/bullet-private → {instanceServers, token}."""
    resp = client.post(
        f"{base_url.rstrip('/')}/api/v1/bullet-private",
        headers=api_sign_headers,
        content="",
    )
    resp.raise_for_status()
    payload = resp.json()
    if payload.get("code") != "200000":
        raise RuntimeError(f"bullet-private failed: {payload.get('msg')}")
    data = payload.get("data") or {}
    if not data.get("token"):
        raise RuntimeError("bullet-private missing token")
    return data


class KuCoinPrivateWs:
    """Reconnecting private WS stub — events deduped; REST reconcile on disconnect."""

    def __init__(
        self,
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        reconcile: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.on_event = on_event
        self.reconcile = reconcile
        self._connected = False
        self._seen: set[str] = set()
        self._stop = threading.Event()

    def connect(self) -> None:
        self._connected = True
        logger.info("kucoin private ws connected (REST fallback armed)")

    def disconnect(self) -> None:
        self._connected = False
        if self.reconcile:
            try:
                self.reconcile()
            except Exception as exc:
                logger.warning("ws disconnect reconcile failed: %s", exc)

    def handle_message(self, msg: dict[str, Any]) -> None:
        if not self._connected:
            return
        eid = str(msg.get("id") or msg.get("orderId") or msg.get("clientOid") or "")
        if eid and eid in self._seen:
            return
        if eid:
            self._seen.add(eid)
        if self.on_event:
            self.on_event(msg)

    def run_reconnect_loop(self, *, max_backoff: float = 30.0) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            try:
                self.connect()
                backoff = 1.0
                time.sleep(1.0)
            except Exception:
                time.sleep(backoff)
                backoff = min(max_backoff, backoff * 2)
        self.disconnect()

    def stop(self) -> None:
        self._stop.set()