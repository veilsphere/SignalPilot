"""Capital-readiness: secrets at rest, stale instance lock, mode safety, KuCoin reconcile."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest
from cryptography.fernet import Fernet

from signalpilot.envfile import parse_env_text, upsert_env_keys
from signalpilot.exchange.capabilities import SUPPORTED_VENUES
from signalpilot.exchange.factory import create_adapter
from signalpilot.exchange.kucoin_ws import KuCoinPrivateWs
from signalpilot.exchange.shadow import ShadowExchangeWrapper
from signalpilot.config import load_config
from signalpilot.locking import InstanceLock
from signalpilot.secrets import Secrets
from signalpilot.security.at_rest import (
    ENC_PREFIX,
    decrypt_if_needed,
    encrypt_if_enabled,
)


@pytest.fixture()
def fernet_key(monkeypatch: pytest.MonkeyPatch) -> str:
    key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("SIGNALPILOT_SECRETS_KEY", key)
    return key


def test_encrypt_decrypt_roundtrip(fernet_key: str) -> None:
    plain = "test-api-key-value"
    enc = encrypt_if_enabled("SIGNALPILOT_EXCHANGE_API_KEY", plain)
    assert enc.startswith(ENC_PREFIX)
    assert decrypt_if_needed(enc) == plain
    assert encrypt_if_enabled("SIGNALPILOT_OTHER", plain) == plain


def test_env_file_upsert_encrypts_secret(tmp_path: Path, fernet_key: str) -> None:
    env = tmp_path / ".env"
    upsert_env_keys(
        {"SIGNALPILOT_EXCHANGE_API_KEY": "sekret"},
        path=env,
    )
    raw = env.read_text(encoding="utf-8")
    assert "sekret" not in raw
    assert ENC_PREFIX in raw
    parsed = parse_env_text(raw)
    assert parsed["SIGNALPILOT_EXCHANGE_API_KEY"] == "sekret"


def test_stale_pid_allows_acquire_after_crash(tmp_path: Path) -> None:
    db = tmp_path / "signalpilot.db"
    lock = InstanceLock(db)
    lock.acquire()
    lock.release()
    dead_pid = 9_999_999
    assert not InstanceLock._pid_alive(dead_pid)
    lock.pid_path.write_text(str(dead_pid), encoding="utf-8")
    with InstanceLock(db) as live:
        assert live.pid_path.read_text(encoding="utf-8").strip() == str(
            __import__("os").getpid()
        )


def test_kucoin_ws_disconnect_invokes_reconcile() -> None:
    seen: list[str] = []
    ws = KuCoinPrivateWs(
        base_url="https://api.kucoin.com",
        http_client=MagicMock(),
        auth_headers_factory=lambda: {},
        reconcile=lambda: seen.append("ok") or {},
    )
    ws._connected = True
    ws.disconnect()
    assert seen == ["ok"]


@pytest.mark.parametrize("venue", SUPPORTED_VENUES)
def test_shadow_factory_wraps_every_venue(venue: str) -> None:
    cfg = load_config(overrides={"mode": "shadow", "exchange": {"name": venue}})
    ad = create_adapter(cfg, Secrets())
    assert isinstance(ad, ShadowExchangeWrapper)


def test_l3_partial_reduction_decimal(tmp_path: Path) -> None:
    """33.333% of 3 units → 1.0 sold, 2.0 left (no float drift)."""
    from signalpilot.emergency.actions import execute_authorized_reduction
    from signalpilot.exchange.paper import PaperBroker
    from signalpilot.storage import db as storage

    conn = storage.connect(tmp_path / "dec.db")
    storage.init_schema(conn)
    storage.upsert_position(
        conn,
        signal_id="d",
        symbol="BTC/USDT",
        side="long",
        qty=3.0,
        entry_price=100.0,
        status="open",
        has_stop=True,
    )
    broker = PaperBroker()
    broker.connect()
    broker.seed_market("BTC/USDT")
    broker.set_ticker("BTC/USDT", last=100.0)
    broker.account.positions["BTC/USDT"] = {"size": 3.0, "entry_price": 100.0}
    execute_authorized_reduction(conn, broker, reduce_pct=33.333333333333336)
    row = conn.execute("SELECT qty FROM positions WHERE signal_id='d'").fetchone()
    assert row is not None
    assert float(row[0]) == pytest.approx(2.0, rel=1e-9)
    conn.close()