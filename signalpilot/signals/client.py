"""MyTraderBot HTTP client for documented `/ext/*` subscriber routes."""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

import httpx

from signalpilot import __version__
from signalpilot.signals.models import (
    NormalizedSignal,
    extract_signal_items,
    normalize_signal,
)

logger = logging.getLogger(__name__)


class MtbClientError(Exception):
    """Base error for MyTraderBot API failures."""

    def __init__(self, message: str, *, status_code: int | None = None, body: Any = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body


class MtbAuthError(MtbClientError):
    """HTTP 401/403 from the subscriber API."""


class MtbRateLimitError(MtbClientError):
    """HTTP 429; honor Retry-After when present."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = 429,
        body: Any = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, status_code=status_code, body=body)
        self.retry_after = retry_after


class TokenBucket:
    """Simple thread-safe token bucket (requests per minute)."""

    def __init__(self, rate_per_minute: int) -> None:
        self.capacity = max(1, rate_per_minute)
        self.tokens = float(self.capacity)
        self.refill_per_second = self.capacity / 60.0
        self._updated = time.monotonic()
        self._lock = threading.Lock()

    def acquire(self, *, block: bool = True) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                elapsed = now - self._updated
                self._updated = now
                self.tokens = min(self.capacity, self.tokens + elapsed * self.refill_per_second)
                if self.tokens >= 1.0:
                    self.tokens -= 1.0
                    return
                if self.refill_per_second:
                    wait = (1.0 - self.tokens) / self.refill_per_second
                else:
                    wait = 1.0
            if not block:
                raise MtbRateLimitError("Local rate limit exceeded", retry_after=wait)
            time.sleep(max(wait, 0.01))


class MtbClient:
    """HTTP client for documented `/ext/*` subscriber routes.

    All calls share one timeout, User-Agent ``signalpilot/<version>``, and a
    token-bucket rate limiter (default ≤ 50/min).
    """

    def __init__(
        self,
        *,
        base_url: str = "https://mytraderbot.online/api/v1",
        api_key: str | None = None,
        rate_limit_per_minute: int = 50,
        timeout_seconds: float = 30.0,
        user_agent: str | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.rate_limit_per_minute = rate_limit_per_minute
        self.timeout_seconds = timeout_seconds
        self.user_agent = user_agent or f"signalpilot/{__version__}"
        self._bucket = TokenBucket(rate_limit_per_minute)
        self._client = httpx.Client(
            base_url=self.base_url,
            timeout=timeout_seconds,
            headers=self._default_headers(),
            transport=transport,
        )

    def _default_headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "User-Agent": self.user_agent,
        }
        if self.api_key:
            headers["X-API-Key"] = self.api_key
        return headers

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> MtbClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _raise_for_status(self, response: httpx.Response) -> None:
        status = response.status_code
        try:
            body: Any = response.json()
        except Exception:
            body = response.text

        detail = ""
        if isinstance(body, dict) and "detail" in body:
            detail = str(body["detail"])
        elif isinstance(body, str):
            detail = body[:200]

        if status in (401, 403):
            raise MtbAuthError(
                detail or f"MyTraderBot auth error HTTP {status}",
                status_code=status,
                body=body,
            )
        if status == 429:
            retry_after: float | None = None
            ra = response.headers.get("Retry-After")
            if ra:
                try:
                    retry_after = float(ra)
                except ValueError:
                    retry_after = None
            raise MtbRateLimitError(
                detail or "MyTraderBot rate limit (HTTP 429)",
                status_code=status,
                body=body,
                retry_after=retry_after,
            )
        if status >= 400:
            raise MtbClientError(
                detail or f"MyTraderBot HTTP {status}",
                status_code=status,
                body=body,
            )

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        max_retries_on_429: int = 3,
    ) -> Any:
        """Perform a rate-limited request. Never calls ``/lab/*``."""
        if "/lab/" in path:
            raise MtbClientError("Refusing to call /lab/* with subscriber client")

        attempt = 0
        while True:
            self._bucket.acquire()
            response = self._client.request(method, path, params=params)
            try:
                self._raise_for_status(response)
            except MtbRateLimitError as exc:
                attempt += 1
                if attempt > max_retries_on_429:
                    raise
                wait = exc.retry_after if exc.retry_after is not None else min(2**attempt, 30)
                logger.warning("HTTP 429 from MyTraderBot; backing off %.1fs", wait)
                time.sleep(wait)
                continue
            if not response.content:
                return None
            try:
                return response.json()
            except Exception as exc:
                raise MtbClientError(
                    "Invalid JSON from MyTraderBot",
                    status_code=response.status_code,
                    body=response.text,
                ) from exc

    def get_me(self) -> dict[str, Any]:
        """GET /ext/me"""
        payload = self.request("GET", "/ext/me")
        if not isinstance(payload, dict):
            raise MtbClientError("Unexpected /ext/me payload", body=payload)
        return payload

    def list_signals_raw(
        self,
        *,
        only_open: bool = True,
        symbol: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "only_open": str(only_open).lower(),
            "limit": limit,
        }
        if symbol:
            params["symbol"] = symbol
        payload = self.request("GET", "/ext/signals", params=params)
        return extract_signal_items(payload)

    def list_signals(
        self,
        *,
        only_open: bool = True,
        symbol: str | None = None,
        limit: int = 50,
    ) -> list[NormalizedSignal]:
        """GET /ext/signals — returns normalized rows; drops rows without id."""
        # #region agent log
        def _agent_dbg(hypothesis_id: str, message: str, data: dict) -> None:
            try:
                import json as _json
                import time as _time
                from pathlib import Path as _Path

                _payload = {
                    "sessionId": "7dcde0",
                    "runId": "post-fix",
                    "hypothesisId": hypothesis_id,
                    "location": "signalpilot/signals/client.py:list_signals",
                    "message": message,
                    "data": data,
                    "timestamp": int(_time.time() * 1000),
                }
                _path = _Path("/home/admin/Documents/SignalPilot/.cursor/debug-7dcde0.log")
                _path.parent.mkdir(parents=True, exist_ok=True)
                with _path.open("a", encoding="utf-8") as _fh:
                    _fh.write(_json.dumps(_payload, default=str) + "\n")
            except Exception:
                pass

        # #endregion

        raw_items = self.list_signals_raw(only_open=only_open, symbol=symbol, limit=limit)
        # #region agent log
        first = raw_items[0] if raw_items else None
        _agent_dbg(
            "H-E",
            "list_signals raw extract",
            {
                "count": len(raw_items),
                "first_type": type(first).__name__ if first is not None else None,
                "first_keys": sorted(str(k) for k in first.keys())[:80] if isinstance(first, dict) else None,
                "first_id_candidates": (
                    {
                        k: first.get(k)
                        for k in ("id", "signal_id", "signalId", "uuid")
                        if isinstance(first, dict) and k in first
                    }
                    if isinstance(first, dict)
                    else None
                ),
            },
        )
        # #endregion
        out: list[NormalizedSignal] = []
        for item in raw_items:
            signal = normalize_signal(item)
            if signal is not None:
                out.append(signal)
        return out

    def get_signal_raw(self, signal_id: str) -> dict[str, Any]:
        payload = self.request("GET", f"/ext/signals/{signal_id}")
        items = extract_signal_items(payload)
        if not items:
            raise MtbClientError(f"Signal {signal_id} not found or empty payload", body=payload)
        return items[0]

    def get_signal(self, signal_id: str) -> NormalizedSignal:
        """GET /ext/signals/{id}"""
        signal = normalize_signal(self.get_signal_raw(signal_id))
        if signal is None:
            raise MtbClientError(f"Signal {signal_id} missing resolvable id")
        return signal

    def get_journal(self) -> Any:
        """GET /ext/journal (optional helper)."""
        return self.request("GET", "/ext/journal")

    def get_journal_stats(self) -> Any:
        """GET /ext/journal/stats (optional helper)."""
        return self.request("GET", "/ext/journal/stats")

    def get_performance(self) -> Any:
        """GET /ext/performance (optional helper for site-reported stats)."""
        return self.request("GET", "/ext/performance")
