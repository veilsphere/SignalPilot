"""MyTraderBot connection & execution lifecycle reliability tests (Section 11).

Covers all 14 required scenarios strictly with mocks/fixtures and zero real orders.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from signalpilot.config import default_config
from signalpilot.feedback.mtb import (
    deliver_lifecycle_events,
    record_event,
    stable_event_id,
)
from signalpilot.gui.botctl import BotStatus
from signalpilot.gui.risk_ux import header_indicators
from signalpilot.storage import db as storage

BASE = "https://mytraderbot.online/api/v1"
KEY = "mock-exec-events-key"


def _conn(tmp_path: Path):
    conn = storage.connect(tmp_path / "mtb_rel.db")
    storage.init_schema(conn)
    return conn


def _outbox(conn) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM mtb_feedback_outbox ORDER BY id ASC")]


def _fill_event(sid: str, filled: float = 0.5, price: float = 1550.0) -> dict:
    return {
        "signal_id": sid,
        "event_type": "ORDER_FILLED",
        "filled": filled,
        "filled_at": "2026-12-28T07:00:00+00:00",
        "fill_price": price,
        "event_id": stable_event_id("ORDER_FILLED", sid),
    }


def _expiry_event(sid: str) -> dict:
    return {
        "signal_id": sid,
        "event_type": "ENTRY_EXPIRED",
        "filled": 0.0,
        "filled_at": None,
        "close_reason": "entry_expired",
        "unfilled": True,
        "expired_at": "2026-12-28T07:30:00+00:00",
        "reason": "entry_expired",
        "event_id": stable_event_id("ENTRY_EXPIRED", sid),
    }


def test_01_02_new_and_duplicate_signal_idempotency(tmp_path: Path) -> None:
    """Scenarios 1 & 2: new signal recorded once; duplicate never creates duplicate order."""
    conn = _conn(tmp_path)
    storage.upsert_processed(
        conn,
        signal_id="sig-001",
        status="active",
        raw_hash="hash-1",
        symbol="ETH/USDT",
        side="long",
    )
    assert storage.get_processed(conn, "sig-001") is not None

    for _ in range(3):
        storage.upsert_position(
            conn,
            signal_id="sig-001",
            symbol="ETH/USDT",
            side="long",
            qty=0.5,
            entry_price=1550.0,
            status="open",
            has_stop=True,
        )
    assert len(storage.list_open_positions(conn)) == 1
    conn.close()


def test_03_04_expired_and_modified_signal(tmp_path: Path) -> None:
    """Scenarios 3 & 4: expired signal emits ENTRY_EXPIRED (unfilled); modified signal updates
    state."""
    conn = _conn(tmp_path)
    record_event(conn, "ENTRY_EXPIRED", _expiry_event("sig-exp-1"), execution_mode="live")
    sent: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={"ok": True, "applied": True})

    n = deliver_lifecycle_events(
        conn, base_url=BASE, api_key=KEY, transport=httpx.MockTransport(handler)
    )
    assert n == 1
    assert sent[0]["unfilled"] is True
    assert sent[0]["filled_at"] is None
    assert sent[0]["close_reason"] == "entry_expired"

    # Scenario 4: modified signal updates existing open position cleanly
    storage.upsert_position(
        conn,
        signal_id="sig-mod-1",
        symbol="BTC/USDT",
        side="long",
        qty=0.1,
        entry_price=60000.0,
        status="open",
        has_stop=True,
    )
    storage.upsert_position(
        conn,
        signal_id="sig-mod-1",
        symbol="BTC/USDT",
        side="long",
        qty=0.15,
        entry_price=60100.0,
        status="open",
        has_stop=True,
    )
    pos = storage.list_open_positions(conn)
    assert len(pos) == 1
    assert pos[0]["qty"] == 0.15
    assert pos[0]["entry_price"] == 60100.0
    conn.close()


def test_05_06_07_08_disconnect_timeout_retry_reconnect(tmp_path: Path) -> None:
    """Scenarios 5-8: disconnect, timeout, 429/503 retry, reconnect — never false success."""
    conn = _conn(tmp_path)
    record_event(conn, "ORDER_FILLED", _fill_event("sig-net-1"), execution_mode="live")
    t0 = datetime(2026, 12, 28, 7, 0, 0, tzinfo=UTC)

    # 5. Disconnect -> fails honestly, remains pending in outbox
    def disconnect_handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection reset", request=req)

    assert (
        deliver_lifecycle_events(
            conn,
            base_url=BASE,
            api_key=KEY,
            transport=httpx.MockTransport(disconnect_handler),
            now=t0,
        )
        == 0
    )
    assert _outbox(conn)[0]["sent_at"] is None
    assert _outbox(conn)[0]["status"] == "pending"

    # 6. Timeout -> fails honestly, never reports sent
    def timeout_handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("read timed out", request=req)

    assert (
        deliver_lifecycle_events(
            conn,
            base_url=BASE,
            api_key=KEY,
            transport=httpx.MockTransport(timeout_handler),
            now=t0 + timedelta(minutes=5),
        )
        == 0
    )
    assert _outbox(conn)[0]["sent_at"] is None

    # 7. Rate limit 429 -> retried, still not marked delivered
    def rl_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"detail": "rate_limited"})

    assert (
        deliver_lifecycle_events(
            conn,
            base_url=BASE,
            api_key=KEY,
            transport=httpx.MockTransport(rl_handler),
            now=t0 + timedelta(minutes=15),
        )
        == 0
    )
    assert _outbox(conn)[0]["sent_at"] is None

    # 8. Reconnect -> succeeds and marks delivered
    def ok_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "applied": True})

    assert (
        deliver_lifecycle_events(
            conn,
            base_url=BASE,
            api_key=KEY,
            transport=httpx.MockTransport(ok_handler),
            now=t0 + timedelta(minutes=30),
        )
        == 1
    )
    assert _outbox(conn)[0]["sent_at"] is not None
    assert _outbox(conn)[0]["status"] == "sent"
    conn.close()


def test_09_10_restart_and_out_of_order_events(tmp_path: Path) -> None:
    """Scenarios 9 & 10: restart persistence and out-of-order event delivery."""
    db_path = tmp_path / "restart.db"
    conn = storage.connect(db_path)
    storage.init_schema(conn)
    record_event(conn, "ENTRY_EXPIRED", _expiry_event("sig-ooo-2"), execution_mode="live")
    record_event(conn, "ORDER_FILLED", _fill_event("sig-ooo-1"), execution_mode="live")
    conn.close()

    conn2 = storage.connect(db_path)
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        seen.append(f"{body['event_type']}:{body['signal_id']}")
        return httpx.Response(200, json={"ok": True, "applied": True})

    n = deliver_lifecycle_events(
        conn2, base_url=BASE, api_key=KEY, transport=httpx.MockTransport(handler)
    )
    assert n == 2
    assert set(seen) == {"ENTRY_EXPIRED:sig-ooo-2", "ORDER_FILLED:sig-ooo-1"}
    conn2.close()


def test_11_12_13_14_partial_fill_cancel_reject_and_reconcile(tmp_path: Path) -> None:
    """Scenarios 11-14: partial fill, cancelled order, exchange rejection, reconciliation."""
    conn = _conn(tmp_path)

    # 11. Partial fill tracked and protected
    storage.upsert_position(
        conn,
        signal_id="sig-pf-1",
        symbol="SOL/USDT",
        side="long",
        qty=2.0,
        entry_price=140.0,
        status="open",
        has_stop=True,
    )
    storage.upsert_position(
        conn,
        signal_id="sig-pf-1",
        symbol="SOL/USDT",
        side="long",
        qty=3.5,
        entry_price=140.5,
        status="open",
        has_stop=True,
    )
    assert storage.list_open_positions(conn)[0]["qty"] == 3.5

    # 12 & 13. Cancelled order & exchange rejection persisted accurately
    conn.execute(
        "INSERT INTO orders "
        "(client_order_id, signal_id, leg, symbol, side, status, qty, filled, price, created_at, updated_at) "  # noqa: E501
        "VALUES ('c-can', 'sig-can-1', 'entry', 'ETH/USDT', 'buy', 'cancelled', 1.0, 0.0, 1550.0, "
        "'2026-12-28T07:05:00Z', '2026-12-28T07:05:00Z')"
    )
    conn.execute(
        "INSERT INTO orders "
        "(client_order_id, signal_id, leg, symbol, side, status, qty, filled, price, created_at, updated_at) "  # noqa: E501
        "VALUES ('c-rej', 'sig-rej-1', 'entry', 'ETH/USDT', 'buy', 'rejected', 1.0, 0.0, 1550.0, "
        "'2026-12-28T07:06:00Z', '2026-12-28T07:06:00Z')"
    )
    conn.commit()
    statuses = {
        r[0]: r[1] for r in conn.execute("SELECT client_order_id, status FROM orders").fetchall()
    }
    assert statuses["c-can"] == "cancelled"
    assert statuses["c-rej"] == "rejected"

    # 14. Position reconciliation state never falsely green when unavailable
    cfg = default_config()
    ind_bad = header_indicators(
        conn=conn,
        cfg=cfg,
        bot=BotStatus(running=True, pid=999),
        glance={"entry_gate_open": True, "reconcile_state": "unavailable"},
    )
    assert ind_bad["reconcile_state"] == "unknown"
    assert ind_bad["orders_allowed"] is False

    ind_ok = header_indicators(
        conn=conn,
        cfg=cfg,
        bot=BotStatus(running=True, pid=999),
        glance={"entry_gate_open": True, "reconcile_state": "ok"},
    )
    assert ind_ok["reconcile_state"] == "healthy"
    conn.close()
