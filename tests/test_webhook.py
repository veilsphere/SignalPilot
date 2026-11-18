"""Phase 1: optional webhook HMAC verification."""

from __future__ import annotations

import hashlib
import hmac
import json
import time

from signalpilot.signals.webhook import parse_webhook_body, verify_mtb_signature


def _sign(secret: str, body: bytes, ts: int) -> str:
    digest = hmac.new(
        secret.encode("utf-8"),
        f"{ts}.".encode() + body,
        hashlib.sha256,
    ).hexdigest()
    return f"t={ts},v1={digest}"


def test_verify_signature_ok() -> None:
    secret = "whsec_test"
    body = b'{"id":"1"}'
    ts = int(time.time())
    header = _sign(secret, body, ts)
    assert verify_mtb_signature(
        raw_body=body, header_value=header, signing_secret=secret, now=float(ts)
    )


def test_verify_rejects_skew() -> None:
    secret = "whsec_test"
    body = b"{}"
    ts = int(time.time()) - 1000
    header = _sign(secret, body, ts)
    assert not verify_mtb_signature(
        raw_body=body, header_value=header, signing_secret=secret, now=time.time()
    )


def test_verify_rejects_bad_sig() -> None:
    assert not verify_mtb_signature(
        raw_body=b"{}",
        header_value=f"t={int(time.time())},v1=deadbeef",
        signing_secret="x",
    )


def test_parse_webhook_body() -> None:
    raw = json.dumps(
        {
            "event": "signal.created",
            "data": {
                "id": "w1",
                "symbol": "BTCUSDT",
                "side": "long",
                "sl": 1,
                "tp": 2,
            },
        }
    ).encode("utf-8")
    events = parse_webhook_body(raw)
    assert len(events) == 1
    assert events[0].kind == "SignalOpened"
    assert events[0].signal.id == "w1"
