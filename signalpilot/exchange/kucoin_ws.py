"""KuCoin private WebSocket with bullet token + reconnect + REST reconcile."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

import httpx

logger = logging.getLogger(__name__)


def fetch_private_bullet(
    client: httpx.Client,
    *,
    base_url: str,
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
    """Private stream session: obtain bullet token, dedupe events, reconcile on disconnect."""

    def __init__(
        self,
        *,
        base_url: str,
        http_client: httpx.Client,
        auth_headers_factory: Callable[[], dict[str, str]],
        on_event: Callable[[dict[str, Any]], None] | None = None,
        reconcile: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.base_url = base_url
        self._http = http_client
        self._auth_headers_factory = auth_headers_factory
        self.on_event = on_event
        self.reconcile = reconcile
        self.token: str | None = None
        self.reconnect_count = 0
        self._connected = False
        self._seen: set[str] = set()
        self._stop = threading.Event()
        self.ws_events_handled = 0

    def connect_via_bullet(self) -> None:
        data = fetch_private_bullet(
            self._http,
            base_url=self.base_url,
            api_sign_headers=self._auth_headers_factory(),
        )
        self.token = str(data["token"])
        self._connected = True
        self._seen.clear()
        self.reconnect_count += 1
        logger.info("kucoin ws token acquired reconnect=%s", self.reconnect_count)

    def disconnect(self) -> None:
        was = self._connected
        self._connected = False
        self.token = None
        if was and self.reconcile:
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
        self.ws_events_handled += 1
        if self.on_event:
            self.on_event(msg)

    @staticmethod
    def normalize_order_event(msg: dict[str, Any]) -> dict[str, Any] | None:
        """Map KuCoin private order payload to a minimal reconcile dict."""
        data = msg.get("data") if isinstance(msg.get("data"), dict) else msg
        if not isinstance(data, dict):
            return None
        cid = data.get("clientOid") or data.get("clientOrderId")
        if not cid:
            return None
        return {
            "clientOrderId": str(cid),
            "id": data.get("orderId") or data.get("id"),
            "status": data.get("status") or data.get("orderStatus"),
            "symbol": data.get("symbol"),
            "filled": data.get("filledSize") or data.get("dealSize") or data.get("filled"),
        }

    def run_reconnect_loop(self, *, max_iters: int = 3, max_backoff: float = 5.0) -> None:
        backoff = 0.5
        for _ in range(max_iters):
            if self._stop.is_set():
                break
            try:
                self.connect_via_bullet()
                backoff = 0.5
                time.sleep(0.01)
            except Exception:
                self.disconnect()
                time.sleep(backoff)
                backoff = min(max_backoff, backoff * 2)
        self.disconnect()

    def stop(self) -> None:
        self._stop.set()
