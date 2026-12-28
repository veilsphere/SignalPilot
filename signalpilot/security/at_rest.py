"""Local Fernet encryption for secrets persisted in .env (not cloud KMS)."""

from __future__ import annotations

import logging
import os
from typing import Final

logger = logging.getLogger(__name__)

ENV_SECRETS_KEY = "SIGNALPILOT_SECRETS_KEY"
ENC_PREFIX: Final = "enc:v1:"

SECRET_ENV_KEYS: frozenset[str] = frozenset(
    {
        "SIGNALPILOT_MTB_API_KEY",
        "SIGNALPILOT_EXCHANGE_API_KEY",
        "SIGNALPILOT_EXCHANGE_API_SECRET",
        "SIGNALPILOT_EXCHANGE_PASSPHRASE",
        "SIGNALPILOT_EXCHANGE_UID",
        "SIGNALPILOT_SIGNING_SECRET",
        "SIGNALPILOT_TELEGRAM_BOT_TOKEN",
    }
)


def _fernet():
    try:
        from cryptography.fernet import Fernet, InvalidToken
    except ImportError:
        return None, None
    return Fernet, InvalidToken


def encryption_enabled() -> bool:
    return bool(os.environ.get(ENV_SECRETS_KEY))


def _key_bytes() -> bytes | None:
    raw = os.environ.get(ENV_SECRETS_KEY)
    if not raw:
        return None
    return raw.strip().encode("ascii")


def encrypt_if_enabled(key: str, value: str) -> str:
    if key not in SECRET_ENV_KEYS or not encryption_enabled():
        return value
    Fernet, _ = _fernet()
    kb = _key_bytes()
    if Fernet is None or kb is None:
        logger.warning("encryption requested but cryptography or key missing")
        return value
    try:
        f = Fernet(kb)
        token = f.encrypt(value.encode("utf-8")).decode("ascii")
        return f"{ENC_PREFIX}{token}"
    except Exception as exc:
        logger.warning("encrypt failed for %s: %s", key, type(exc).__name__)
        return value


def decrypt_if_needed(value: str) -> str:
    if not value.startswith(ENC_PREFIX):
        return value
    Fernet, InvalidToken = _fernet()
    kb = _key_bytes()
    if Fernet is None or kb is None:
        logger.warning("encrypted value present but decryption unavailable")
        return ""
    try:
        f = Fernet(kb)
        raw = value[len(ENC_PREFIX) :].encode("ascii")
        return f.decrypt(raw).decode("utf-8")
    except Exception:
        if InvalidToken is not None:
            logger.warning("decrypt failed: invalid token or key")
        return ""


def maybe_encrypt_map(values: dict[str, str]) -> dict[str, str]:
    return {k: encrypt_if_enabled(k, v) for k, v in values.items()}


def maybe_decrypt_map(values: dict[str, str]) -> dict[str, str]:
    return {k: decrypt_if_needed(v) for k, v in values.items()}
