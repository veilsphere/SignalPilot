"""Local webhook receiver for MyTraderBot per-key HTTPS push events.

Verifies ``X-MTB-Signature: t=<unix>,v1=<hex>`` (HMAC-SHA256 over ``f"{t}."+raw_body``,
±300s skew) as documented at https://mytraderbot.online/en/docs/api/webhooks.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from signalpilot.signals.events import SignalEvent, SignalEventKind
from signalpilot.signals.models import (
    NormalizedSignal,
    normalize_signal,
    sort_signals_for_processing,
)

logger = logging.getLogger(__name__)

WebhookHandler = Callable[[SignalEvent], None]

MAX_SKEW_SECONDS = 300

_EVENT_KIND_MAP: dict[str, SignalEventKind] = {
    "signal.created": "SignalOpened",
    "signal.updated": "SignalUpdated",
    "signal.target_hit": "SignalTargetHit",
    "signal.closed": "SignalClosed",
    "signal.cancelled": "SignalCancelled",
}


def verify_mtb_signature(
    *,
    raw_body: bytes,
    header_value: str | None,
    signing_secret: str,
    now: float | None = None,
    tolerance_seconds: int = MAX_SKEW_SECONDS,
) -> bool:
    """Verify ``X-MTB-Signature: t=<unix>,v1=<hex>`` (HMAC-SHA256 of ``{t}.`` + raw body).

    Constant-time compare. Rejects if ``|now - t| > tolerance_seconds`` (default 300).
    """
    if not header_value:
        return False
    parts: dict[str, str] = {}
    for piece in header_value.split(","):
        piece = piece.strip()
        if "=" not in piece:
            continue
        key, value = piece.split("=", 1)
        parts[key.strip()] = value.strip()
    ts_raw = parts.get("t")
    sig = parts.get("v1")
    if not ts_raw or not sig:
        return False
    try:
        ts = int(ts_raw)
    except ValueError:
        return False
    current = now if now is not None else time.time()
    if abs(current - ts) > tolerance_seconds:
        return False
    payload = f"{ts}.".encode() + raw_body
    expected = hmac.new(
        signing_secret.encode("utf-8"),
        payload,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, sig)


def _kind_from_envelope(data: dict[str, Any]) -> SignalEventKind:
    et = str(data.get("event") or data.get("type") or "").strip().lower()
    if et in _EVENT_KIND_MAP:
        return _EVENT_KIND_MAP[et]
    if "creat" in et or "open" in et:
        return "SignalOpened"
    if "target" in et or "tp" in et:
        return "SignalTargetHit"
    if "cancel" in et:
        return "SignalCancelled"
    if "close" in et or "manually_closed" in et or "manual_close" in et:
        return "SignalClosed"
    if "update" in et:
        return "SignalUpdated"
    return "SignalOpened"


def parse_webhook_body(raw_body: bytes) -> list[SignalEvent]:
    """Parse JSON body into internal events (canonical ``data`` signal object)."""
    try:
        data: Any = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid JSON body: {exc}") from exc

    events: list[SignalEvent] = []
    # Tolerate {event, data}, {type, signal}, or raw signal / list.
    candidates: list[Any] = []
    event_id: str | None = None
    if isinstance(data, list):
        candidates = data
        kind: SignalEventKind = "SignalOpened"
    elif isinstance(data, dict):
        event_id = str(data["event_id"]) if data.get("event_id") is not None else None
        kind = _kind_from_envelope(data)
        if "data" in data and isinstance(data["data"], (dict, list)):
            inner = data["data"]
            candidates = inner if isinstance(inner, list) else [inner]
        elif "signal" in data and isinstance(data["signal"], dict):
            candidates = [data["signal"]]
        else:
            candidates = [data]
    else:
        raise ValueError("webhook body must be object or array")

    normalized: list[tuple[Any, NormalizedSignal]] = []
    for item in candidates:
        signal = normalize_signal(item)
        if signal is None:
            continue
        normalized.append((item, signal))
    if len(normalized) > 1:
        ordered = sort_signals_for_processing([s for _, s in normalized])
        order_ids = [s.id for s in ordered]
        normalized.sort(key=lambda p: order_ids.index(p[1].id))

    for item, signal in normalized:
        # Prefer envelope event; fall back to signal.status for bare payloads.
        item_kind = kind
        if isinstance(data, list) or (
            isinstance(data, dict)
            and not (data.get("event") or data.get("type"))
            and item is data
        ):
            if signal.status == "closed":
                item_kind = "SignalClosed"
            elif signal.status == "cancelled":
                item_kind = "SignalCancelled"
        events.append(SignalEvent(kind=item_kind, signal=signal, event_id=event_id))
    return events


def make_handler(
    *,
    signing_secret: str | None,
    on_event: WebhookHandler | None,
    check_delivery_id: Callable[[str], bool] | None = None,
) -> type[BaseHTTPRequestHandler]:
    class HookHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:
            logger.info("webhook: " + fmt, *args)

        def _send(self, code: int, body: dict[str, Any]) -> None:
            payload = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path != "/hooks/mtb":
                self._send(404, {"detail": "not_found"})
                return
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b""
            if signing_secret:
                header = self.headers.get("X-MTB-Signature") or self.headers.get(
                    "X-Signature"
                )
                if not verify_mtb_signature(
                    raw_body=raw,
                    header_value=header,
                    signing_secret=signing_secret,
                ):
                    self._send(401, {"detail": "invalid_signature"})
                    return
            try:
                events = parse_webhook_body(raw)
            except ValueError as exc:
                self._send(400, {"detail": str(exc)})
                return
            delivery_id = self.headers.get("X-MTB-Delivery-Id") or self.headers.get(
                "X-Delivery-Id"
            )
            if delivery_id and check_delivery_id is not None:
                if not check_delivery_id(str(delivery_id)):
                    self._send(409, {"detail": "replay"})
                    return
            for event in events:
                if on_event is not None:
                    on_event(event)
            self._send(200, {"ok": True, "events": len(events)})

        def do_GET(self) -> None:  # noqa: N802
            if urlparse(self.path).path == "/hooks/mtb":
                self._send(
                    200,
                    {
                        "ok": True,
                        "message": (
                            "SignalPilot webhook receiver for MyTraderBot push events. "
                            "POST signed JSON (X-MTB-Signature) to this path."
                        ),
                    },
                )
                return
            self._send(404, {"detail": "not_found"})

    return HookHandler


def serve_webhook(
    *,
    host: str = "127.0.0.1",
    port: int = 8787,
    signing_secret: str | None = None,
    on_event: WebhookHandler | None = None,
    check_delivery_id: Callable[[str], bool] | None = None,
) -> ThreadingHTTPServer:
    """Start a blocking webhook server (Ctrl+C to stop)."""
    handler = make_handler(
        signing_secret=signing_secret,
        on_event=on_event,
        check_delivery_id=check_delivery_id,
    )
    server = ThreadingHTTPServer((host, port), handler)
    logger.info(
        "Webhook listening on http://%s:%s/hooks/mtb (signing=%s)",
        host,
        port,
        "on" if signing_secret else "off",
    )
    server.serve_forever()
    return server
