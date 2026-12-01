"""Load secrets from environment or optional OS keyring. Never from example YAML."""

from __future__ import annotations

import os
from dataclasses import dataclass

ENV_PREFIX = "SIGNALPILOT_"

# Canonical env names (with prefix).
ENV_MTB_API_KEY = f"{ENV_PREFIX}MTB_API_KEY"
ENV_EXCHANGE_API_KEY = f"{ENV_PREFIX}EXCHANGE_API_KEY"
ENV_EXCHANGE_API_SECRET = f"{ENV_PREFIX}EXCHANGE_API_SECRET"
ENV_EXCHANGE_PASSPHRASE = f"{ENV_PREFIX}EXCHANGE_PASSPHRASE"
ENV_EXCHANGE_UID = f"{ENV_PREFIX}EXCHANGE_UID"
ENV_SIGNING_SECRET = f"{ENV_PREFIX}SIGNING_SECRET"

KEYRING_SERVICE = "signalpilot"


class SecretsError(ValueError):
    """Missing or invalid secrets."""


@dataclass(frozen=True)
class Secrets:
    mtb_api_key: str | None = None
    exchange_api_key: str | None = None
    exchange_api_secret: str | None = None
    exchange_passphrase: str | None = None
    exchange_uid: str | None = None
    signing_secret: str | None = None


def _from_keyring(name: str) -> str | None:
    try:
        import keyring
    except ImportError:
        return None
    try:
        value = keyring.get_password(KEYRING_SERVICE, name)
    except Exception:
        return None
    return value or None


def _get(name: str) -> str | None:
    env_name = f"{ENV_PREFIX}{name}"
    value = os.environ.get(env_name) or os.environ.get(name)
    if value:
        return value.strip() or None
    return _from_keyring(name.lower())


def load_secrets(*, require_mtb: bool = False, require_exchange: bool = False) -> Secrets:
    """Load secrets. Prefer SIGNALPILOT_* env vars; fall back to keyring if installed."""
    secrets = Secrets(
        mtb_api_key=_get("MTB_API_KEY"),
        exchange_api_key=_get("EXCHANGE_API_KEY"),
        exchange_api_secret=_get("EXCHANGE_API_SECRET"),
        exchange_passphrase=_get("EXCHANGE_PASSPHRASE"),
        exchange_uid=_get("EXCHANGE_UID"),
        signing_secret=_get("SIGNING_SECRET"),
    )
    if require_mtb and not secrets.mtb_api_key:
        raise SecretsError(
            f"Missing MyTraderBot API key. Set {ENV_MTB_API_KEY} or store it in the OS keyring."
        )
    if require_exchange and (not secrets.exchange_api_key or not secrets.exchange_api_secret):
        raise SecretsError(
            f"Missing exchange credentials. Set {ENV_EXCHANGE_API_KEY} and "
            f"{ENV_EXCHANGE_API_SECRET}."
        )
    return secrets
