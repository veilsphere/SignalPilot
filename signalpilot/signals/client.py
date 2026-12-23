"""MyTraderBot HTTP client for documented `/ext/*` subscriber routes (API v2)."""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Literal

import httpx

from signalpilot import __version__
from signalpilot.signals.models import (
    NormalizedSignal,
    SignalListPage,
    extract_signal_items,
    normalize_signal,
    parse_signal_list_payload,
)

logger = logging.getLogger(__name__)

# OpenAPI: limit maximum 200; docs/rate limit: 60 req/min per API key.
MAX_LIST_LIMIT = 200
DEFAULT_RATE_LIMIT_PER_MINUTE = 60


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
    token-bucket rate limiter (default ≤ 60/min per site docs / OpenAPI).
    """

    def __init__(
        self,
        *,
        base_url: str = "https://mytraderbot.online/api/v1",
        api_key: str | None = None,
        rate_limit_per_minute: int = DEFAULT_RATE_LIMIT_PER_MINUTE,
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
        max_retries_transient: int = 2,
    ) -> Any:
        """Perform a rate-limited request. Never calls ``/lab/*``."""
        if "/lab/" in path:
            raise MtbClientError("Refusing to call /lab/* with subscriber client")

        attempt = 0
        transient_attempt = 0
        while True:
            self._bucket.acquire()
            try:
                response = self._client.request(method, path, params=params)
            except (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError) as exc:
                transient_attempt += 1
                if transient_attempt > max_retries_transient:
                    raise MtbClientError(
                        f"MyTraderBot request timeout: {exc.__class__.__name__}"
                    ) from exc
                wait = min(0.05 * transient_attempt, 1.0)
                logger.warning("Transient MTB network error; retrying in %.2fs", wait)
                time.sleep(wait)
                continue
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
            except MtbClientError as exc:
                if exc.status_code is not None and exc.status_code >= 500:
                    transient_attempt += 1
                    if transient_attempt > max_retries_transient:
                        raise
                    wait = min(0.05 * transient_attempt, 1.0)
                    logger.warning(
                        "Transient MTB HTTP %s; retrying in %.2fs", exc.status_code, wait
                    )
                    time.sleep(wait)
                    continue
                raise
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

    def get_market_regime(self) -> dict[str, Any] | None:
        """GET /ext/market-regime when published; None if route absent."""
        try:
            payload = self.request("GET", "/ext/market-regime")
        except MtbClientError as exc:
            if exc.status_code in (404, 405):
                return None
            raise
        if not isinstance(payload, dict):
            return None
        data = payload.get("data")
        return data if isinstance(data, dict) else payload

    @staticmethod
    def _clamp_limit(limit: int) -> int:
        return max(1, min(int(limit), MAX_LIST_LIMIT))

    def list_signals_page(
        self,
        *,
        only_open: bool = True,
        symbol: str | None = None,
        limit: int = 50,
        updated_since: str | None = None,
        cursor: str | None = None,
        response_format: Literal["cursor", "legacy"] | None = None,
        include_shadow: bool = False,
        market_type: str | None = None,
    ) -> SignalListPage:
        """GET /ext/signals — one cursor page (or legacy envelope).

        Query params from OpenAPI / docs: ``only_open`` (includes partial),
        ``symbol``, ``limit`` (max 200), ``cursor``, ``updated_since`` (inclusive),
        ``format=legacy``, ``include_shadow``.
        """
        params: dict[str, Any] = {
            "only_open": str(only_open).lower(),
            "limit": self._clamp_limit(limit),
        }
        if symbol:
            params["symbol"] = symbol
        if updated_since:
            params["updated_since"] = updated_since
        if cursor:
            params["cursor"] = cursor
        if response_format == "legacy":
            params["format"] = "legacy"
        if include_shadow:
            params["include_shadow"] = "true"
        if market_type:
            mt = str(market_type).strip().lower()
            if mt in ("perpetual", "futures", "future", "perp", "swap"):
                mt = "usdt_swap"
            params["market_type"] = mt
        payload = self.request("GET", "/ext/signals", params=params)
        return parse_signal_list_payload(payload)

    def list_signals_raw(
        self,
        *,
        only_open: bool = True,
        symbol: str | None = None,
        limit: int = 50,
        updated_since: str | None = None,
        cursor: str | None = None,
        response_format: Literal["cursor", "legacy"] | None = None,
        market_type: str | None = None,
    ) -> list[dict[str, Any]]:
        """GET /ext/signals — raw item dicts from a single page."""
        page = self.list_signals_page(
            only_open=only_open,
            symbol=symbol,
            limit=limit,
            updated_since=updated_since,
            cursor=cursor,
            response_format=response_format,
            market_type=market_type,
        )
        return page.raw_items

    def list_signals(
        self,
        *,
        only_open: bool = True,
        symbol: str | None = None,
        limit: int = 50,
        updated_since: str | None = None,
        cursor: str | None = None,
        response_format: Literal["cursor", "legacy"] | None = None,
        market_type: str | None = None,
    ) -> list[NormalizedSignal]:
        """GET /ext/signals — normalized rows for one page; drops rows without id."""
        page = self.list_signals_page(
            only_open=only_open,
            symbol=symbol,
            limit=limit,
            updated_since=updated_since,
            cursor=cursor,
            response_format=response_format,
            market_type=market_type,
        )
        return list(page.items)

    def iter_signal_pages(
        self,
        *,
        only_open: bool = True,
        symbol: str | None = None,
        limit: int = 50,
        updated_since: str | None = None,
        response_format: Literal["cursor", "legacy"] | None = None,
        max_pages: int = 1000,
        market_type: str | None = None,
    ) -> list[SignalListPage]:
        """Follow ``next_cursor`` until ``has_more`` is false (or legacy single page)."""
        pages: list[SignalListPage] = []
        cursor: str | None = None
        for _ in range(max_pages):
            page = self.list_signals_page(
                only_open=only_open,
                symbol=symbol,
                limit=limit,
                updated_since=updated_since,
                cursor=cursor,
                response_format=response_format,
                market_type=market_type,
            )
            pages.append(page)
            if not page.has_more:
                break
            if not page.next_cursor:
                logger.warning(
                    "list_signals has_more=true but next_cursor missing; stopping pagination"
                )
                break
            cursor = page.next_cursor
        return pages

    def get_signal_raw(self, signal_id: str) -> dict[str, Any]:
        payload = self.request("GET", f"/ext/signals/{signal_id}")
        # Live API wraps one signal as ``{"ok": true, "signal": {...}, "server_time"}``.
        if isinstance(payload, dict) and isinstance(payload.get("signal"), dict):
            return payload["signal"]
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
