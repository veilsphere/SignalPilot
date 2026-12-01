"""Seeded market regime must stay UNKNOWN until a real feed arrives."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from signalpilot.regime.consumer import MarketRegimeConsumer, RegimeState
from signalpilot.storage import db as storage


def test_init_schema_seeds_unknown_not_normal(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "r.db")
    storage.init_schema(conn)
    regime = storage.load_market_regime(conn)
    assert regime.state == "UNKNOWN"
    assert regime.source is None
    consumer = MarketRegimeConsumer(conn)
    assert consumer.allows_new_entries()
    conn.close()


def test_seeded_normal_without_ingest_is_migrated(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "old.db")
    storage.init_schema(conn)
    conn.execute("UPDATE market_regime SET state = 'NORMAL', source = NULL WHERE id = 1")
    conn.commit()
    row = conn.execute("SELECT state FROM market_regime WHERE id = 1").fetchone()
    assert row["state"] == "NORMAL"
    storage.init_schema(conn)
    assert storage.load_market_regime(conn).state == "UNKNOWN"
    assert MarketRegimeConsumer(conn).allows_new_entries()
    conn.close()


def test_real_normal_ingest_is_not_migrated_away(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "live.db")
    storage.init_schema(conn)
    consumer = MarketRegimeConsumer(conn)
    consumer.ingest({"state": "NORMAL", "source": "mtb_api"})
    storage.init_schema(conn)
    regime = storage.load_market_regime(conn)
    assert regime.state == "NORMAL"
    assert regime.source == "mtb_api"
    assert consumer.allows_new_entries()
    conn.close()


def test_crisis_and_expired_crisis_still_block(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "c.db")
    storage.init_schema(conn)
    consumer = MarketRegimeConsumer(conn)
    consumer.ingest(
        {
            "state": "CRISIS",
            "source": "mtb_api",
            "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        }
    )
    assert not consumer.allows_new_entries()
    consumer.ingest(
        {
            "state": "CRISIS",
            "source": "mtb_api",
            "expires_at": (datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
        }
    )
    assert consumer.effective_state() == RegimeState.unknown
    assert not consumer.allows_new_entries()
    conn.close()


def test_depeg_still_blocks(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "d.db")
    storage.init_schema(conn)
    consumer = MarketRegimeConsumer(conn)
    assert consumer.ingest_depeg_alert({"confidence": 0.9})
    assert not consumer.allows_new_entries()
    conn.close()
