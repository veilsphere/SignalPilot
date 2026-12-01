"""Local protective-order hygiene when positions are flat."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from signalpilot.execution.leftover_hygiene import cleanup_leftover_protective_orders
from signalpilot.execution.states import OrderState
from signalpilot.storage import db as storage


@pytest.fixture
def conn(tmp_path):
    path = tmp_path / "t.db"
    c = storage.connect(path)
    storage.init_schema(c)
    yield c
    c.close()


def test_cancels_leftover_sl_tp(conn) -> None:
    storage.upsert_order(
        conn,
        client_order_id="sl1",
        signal_id="sig-a",
        leg="sl",
        symbol="BTC/USDT",
        side="sell",
        status="open",
        qty=1.0,
        filled=0.0,
        price=90.0,
        exchange_order_id="ex-sl1",
    )
    storage.upsert_order(
        conn,
        client_order_id="entry1",
        signal_id="sig-b",
        leg="entry",
        symbol="ETH/USDT",
        side="buy",
        status="open",
        qty=1.0,
        filled=0.0,
        price=100.0,
        exchange_order_id="ex-entry1",
    )
    adapter = MagicMock()
    n = cleanup_leftover_protective_orders(conn)
    assert n == 1
    adapter.cancel_order.assert_not_called()
    row = conn.execute(
        "SELECT status FROM orders WHERE client_order_id = ?", ("sl1",)
    ).fetchone()
    assert row[0] == OrderState.cancelled.value.lower()


def test_leaves_open_position_protective(conn) -> None:
    storage.upsert_position(
        conn,
        signal_id="sig-open",
        symbol="BTC/USDT",
        side="long",
        qty=1.0,
        entry_price=100.0,
        status="open",
        has_stop=True,
    )
    storage.upsert_order(
        conn,
        client_order_id="sl-open",
        signal_id="sig-open",
        leg="sl",
        symbol="BTC/USDT",
        side="sell",
        status="open",
        qty=1.0,
        filled=0.0,
        price=90.0,
        exchange_order_id="ex-sl-open",
    )
    assert cleanup_leftover_protective_orders(conn) == 0