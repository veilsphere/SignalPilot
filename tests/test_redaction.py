"""Phase 0: logging / text redaction of secrets."""

from __future__ import annotations

import logging

import pytest

from signalpilot.logging_setup import REDACTED, RedactingFilter, redact_text, setup_logging


def test_redact_mtb_live_prefix() -> None:
    text = "key=mtb_live_abcDEF123_secret_value more"
    out = redact_text(text)
    assert "mtb_live_abcDEF123_secret_value" not in out
    assert REDACTED in out
    assert "abcDEF123" not in out


def test_redact_key_value_patterns() -> None:
    samples = [
        "api_key=supersecret",
        "API_SECRET: hunter2",
        "passphrase = my-pass",
        "SIGNALPILOT_EXCHANGE_API_SECRET=hunter2",
    ]
    for sample in samples:
        out = redact_text(sample)
        assert REDACTED in out
        assert "supersecret" not in out
        assert "hunter2" not in out
        assert "my-pass" not in out


def test_logging_filter_redacts(caplog: pytest.LogCaptureFixture) -> None:
    setup_logging(logging.INFO)
    logger = logging.getLogger("signalpilot.test_redaction")
    logger.addFilter(RedactingFilter())
    with caplog.at_level(logging.INFO, logger="signalpilot.test_redaction"):
        logger.info("connecting with api_key=%s", "mtb_live_SHOULD_NOT_APPEAR")

    joined = " ".join(r.getMessage() for r in caplog.records)
    assert "SHOULD_NOT_APPEAR" not in joined
    assert REDACTED in joined

def test_redact_telegram_bot_token_in_url() -> None:
    fake = "123456789:AAHfakeTokenValue_example-TEST"
    sample = f"HTTP Request: GET https://api.telegram.org/bot{fake}/getUpdates \"HTTP/1.1 200 OK\""
    out = redact_text(sample)
    assert fake not in out
    assert "AAHfakeTokenValue" not in out
    assert f"/bot{REDACTED}/getUpdates" in out
    assert "api.telegram.org" in out


def test_redact_telegram_bot_token_env() -> None:
    fake = "123456789:AAHfakeTokenValue_example-TEST"
    out = redact_text(f"SIGNALPILOT_TELEGRAM_BOT_TOKEN={fake}")
    assert fake not in out
    assert REDACTED in out
