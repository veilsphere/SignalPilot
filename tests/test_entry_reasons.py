"""Entry skip stickiness vs transient retries."""

from __future__ import annotations

import sqlite3

from signalpilot.execution.entry_reasons import is_transient_entry_reason
from signalpilot.gui.i18n import t
from signalpilot.storage import db as storage


def test_definite_kucoin_codes_not_transient() -> None:
    for code in ("200004", "400100", "300003", "100004"):
        reason = f"create_order:KuCoin API {code}: Order size invalid"
        assert not is_transient_entry_reason(reason)


def test_definite_venue_reject_stable_reason_not_transient() -> None:
    assert not is_transient_entry_reason("definite_venue_reject")


def test_network_create_order_stays_transient() -> None:
    assert is_transient_entry_reason("create_order:timeout after 30s")


def test_should_skip_unchanged_holds_definite_reject(conn: sqlite3.Connection) -> None:
    storage.upsert_processed(
        conn,
        signal_id="sig-1",
        status="skipped",
        raw_hash="abc",
        skip_reason="definite_venue_reject",
    )
    assert storage.should_skip_unchanged(conn, "sig-1", "abc") == "definite_venue_reject"


def test_locale_key_for_definite_reject() -> None:
    assert t("skip_reason_definite_venue_reject", "en")


def test_locale_key_stop_beyond_liquidation() -> None:
    assert t("skip_reason_stop_beyond_liquidation", "fa")


import pytest


@pytest.fixture
def conn(tmp_path):
    path = tmp_path / "e.db"
    c = storage.connect(path)
    storage.init_schema(c)
    yield c
    c.close()