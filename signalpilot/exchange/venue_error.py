"""Parse KuCoin / venue errors into structured, redacted fields (no secrets)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from signalpilot.exchange.adapter import ExchangeError
from signalpilot.logging_setup import redact_text

_KUCOIN_API = re.compile(r"KuCoin API (\d+):\s*(.*)", re.S)
_KUCOIN_HTTP = re.compile(r"KuCoin HTTP (\d+):\s*(.*)", re.S)
_INCREMENT = re.compile(r"increment invalid|order size increment|invalid size increment", re.I)

_RATE_LIMIT_CODES = frozenset({"429", "429000", "1015"})
_HEADER_REQUEST_IDS = (
    "gw-request-id",
    "kc-request-id",
    "x-request-id",
    "x-kc-request-id",
)

_DETAIL_CAP = 500


@dataclass(frozen=True)
class VenueErrorInfo:
    http_status: int | None
    official_code: str | None
    message: str | None
    request_id: str | None
    retry_after: float | None
    safe_text: str
    is_rate_limited: bool
    is_definite_reject: bool


def _cap(text: str | None) -> str | None:
    if text is None:
        return None
    t = redact_text(str(text)).strip()
    if len(t) > _DETAIL_CAP:
        return t[:_DETAIL_CAP] + "…"
    return t or None


def _request_id_from_body(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    for key in ("requestId", "request_id", "requestID"):
        val = payload.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return None


def _request_id_from_headers(headers: Any) -> str | None:
    if headers is None:
        return None
    try:
        items = headers.items() if hasattr(headers, "items") else []
    except Exception:
        return None
    for raw_key, val in items:
        key = str(raw_key).lower()
        if key in _HEADER_REQUEST_IDS and val is not None and str(val).strip():
            return str(val).strip()
    return None


def _parse_retry_after(headers: Any) -> float | None:
    if headers is None:
        return None
    try:
        raw = headers.get("Retry-After") or headers.get("retry-after")
    except Exception:
        return None
    if raw is None:
        return None
    text = str(raw).strip()
    try:
        return float(text)
    except ValueError:
        return None


def _definite_from_parts(
    *,
    text: str,
    official_code: str | None,
    http_status: int | None,
) -> bool:
    if http_status == 404 or official_code == "404":
        return False
    if _INCREMENT.search(text):
        return True
    if "below_min_amount" in text or "below_min_size" in text:
        return True
    if official_code is not None and official_code != "200000":
        return True
    match = _KUCOIN_API.search(text)
    if match and match.group(1) != "200000":
        return True
    return False


def definite_reject_from_text(text: str) -> bool:
    """Match ``is_definite_venue_reject`` behavior using parsed API codes."""
    info = parse_from_text(text)
    return info.is_definite_reject


def parse_from_text(text: str) -> VenueErrorInfo:
    text = str(text)
    http_status: int | None = None
    official_code: str | None = None
    message: str | None = None
    request_id: str | None = None
    retry_after: float | None = None

    m_http = _KUCOIN_HTTP.search(text)
    if m_http:
        try:
            http_status = int(m_http.group(1))
        except ValueError:
            http_status = None
        body = m_http.group(2).strip()
        message = body[:200] if body else None
        try:
            payload = json.loads(body)
            if isinstance(payload, dict):
                code = payload.get("code")
                if code is not None:
                    official_code = str(code)
                msg = payload.get("msg") or payload.get("message")
                if msg:
                    message = str(msg)
                request_id = _request_id_from_body(payload) or request_id
        except json.JSONDecodeError:
            pass

    m_api = _KUCOIN_API.search(text)
    if m_api:
        official_code = m_api.group(1)
        msg = (m_api.group(2) or "").strip()
        if msg:
            message = msg

    safe = _cap(text) or ""
    is_rate = http_status == 429 or (
        official_code is not None and official_code in _RATE_LIMIT_CODES
    )
    is_definite = _definite_from_parts(
        text=text, official_code=official_code, http_status=http_status
    )
    return VenueErrorInfo(
        http_status=http_status,
        official_code=official_code,
        message=_cap(message),
        request_id=_cap(request_id),
        retry_after=retry_after,
        safe_text=safe,
        is_rate_limited=is_rate,
        is_definite_reject=is_definite,
    )


def parse_from_exception(exc: BaseException | str) -> VenueErrorInfo:
    if isinstance(exc, ExchangeError):
        http_status = getattr(exc, "http_status", None)
        official_code = getattr(exc, "official_code", None)
        message = getattr(exc, "venue_message", None) or getattr(exc, "message", None)
        request_id = getattr(exc, "request_id", None)
        retry_after = getattr(exc, "retry_after", None)
        if any(
            x is not None for x in (http_status, official_code, message, request_id, retry_after)
        ):
            safe = _cap(str(exc)) or ""
            is_rate = http_status == 429 or (
                official_code is not None and official_code in _RATE_LIMIT_CODES
            )
            is_definite = _definite_from_parts(
                text=str(exc),
                official_code=str(official_code) if official_code is not None else None,
                http_status=http_status,
            )
            return VenueErrorInfo(
                http_status=http_status,
                official_code=str(official_code) if official_code is not None else None,
                message=_cap(str(message) if message is not None else None),
                request_id=_cap(str(request_id) if request_id is not None else None),
                retry_after=float(retry_after) if retry_after is not None else None,
                safe_text=safe,
                is_rate_limited=is_rate,
                is_definite_reject=is_definite,
            )
    return parse_from_text(str(exc))


def parse_http_error(
    status_code: int,
    body_text: str,
    *,
    headers: Any | None = None,
) -> VenueErrorInfo:
    snippet = body_text[:200] if body_text else ""
    base = f"KuCoin HTTP {status_code}: {snippet}"
    info = parse_from_text(base)
    retry_after = _parse_retry_after(headers)
    request_id = _request_id_from_headers(headers) or info.request_id
    try:
        payload = json.loads(body_text) if body_text else None
    except json.JSONDecodeError:
        payload = None
    official_code = info.official_code
    message = info.message
    if isinstance(payload, dict):
        code = payload.get("code")
        if code is not None:
            official_code = str(code)
        msg = payload.get("msg") or payload.get("message")
        if msg:
            message = str(msg)
        request_id = _request_id_from_body(payload) or request_id
    is_rate = status_code == 429 or (
        official_code is not None and official_code in _RATE_LIMIT_CODES
    )
    is_definite = _definite_from_parts(
        text=base, official_code=official_code, http_status=status_code
    )
    return VenueErrorInfo(
        http_status=status_code,
        official_code=official_code,
        message=_cap(message),
        request_id=_cap(request_id),
        retry_after=retry_after,
        safe_text=_cap(base) or "",
        is_rate_limited=is_rate,
        is_definite_reject=is_definite,
    )


def parse_api_error(code: Any, msg: Any, *, request_id: str | None = None) -> VenueErrorInfo:
    code_s = str(code) if code is not None else None
    msg_s = str(msg) if msg is not None else ""
    base = f"KuCoin API {code_s}: {msg_s}"
    is_rate = code_s in _RATE_LIMIT_CODES
    is_definite = _definite_from_parts(text=base, official_code=code_s, http_status=None)
    return VenueErrorInfo(
        http_status=None,
        official_code=code_s,
        message=_cap(msg_s),
        request_id=_cap(request_id),
        retry_after=None,
        safe_text=_cap(base) or "",
        is_rate_limited=is_rate,
        is_definite_reject=is_definite,
    )


def build_exchange_error(info: VenueErrorInfo) -> ExchangeError:
    """Backward-compatible ``str(exc)`` plus structured attributes."""
    if (
        info.http_status is not None
        and info.official_code is None
        and not _KUCOIN_API.search(info.safe_text)
    ):
        text = f"KuCoin HTTP {info.http_status}: {(info.message or '')[:200]}"
    elif info.official_code is not None:
        text = f"KuCoin API {info.official_code}: {info.message or ''}"
    else:
        text = info.safe_text or "exchange_error"
    exc = ExchangeError(text)
    exc.http_status = info.http_status  # type: ignore[attr-defined]
    exc.official_code = info.official_code  # type: ignore[attr-defined]
    exc.venue_message = info.message  # type: ignore[attr-defined]
    exc.request_id = info.request_id  # type: ignore[attr-defined]
    exc.retry_after = info.retry_after  # type: ignore[attr-defined]
    exc.is_rate_limited = info.is_rate_limited  # type: ignore[attr-defined]
    exc.is_definite_reject = info.is_definite_reject  # type: ignore[attr-defined]
    return exc


def should_retry_order_lookup(exc: BaseException) -> bool:
    """Retry GET only on transient HTTP 404, not business rejects."""
    text = str(exc)
    if "KuCoin HTTP 404" in text or "KuCoin API 404:" in text:
        return True
    info = parse_from_exception(exc)
    if info.http_status == 404 or info.official_code == "404":
        return True
    if info.is_definite_reject:
        return False
    return False


# Public aliases used by the KuCoin adapter.
request_id_from_headers = _request_id_from_headers
request_id_from_body = _request_id_from_body
