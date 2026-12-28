"""Regressions for the Dec 2026 bug hunt (panel 500, guardian, risk, queue)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from signalpilot.config import RiskConfig
from signalpilot.risk.limits import KillReason, RiskGuard
from signalpilot.storage import db as storage


def _conn(tmp_path: Path) -> sqlite3.Connection:
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    return conn


def test_signal_feed_query_has_no_outer_alias_in_subquery_order_by() -> None:
    """SQLite < 3.47 rejects outer aliases inside a correlated subquery ORDER BY
    (\"no such column: pos.status\" -> HTTP 500 after login on Debian 13)."""
    import inspect
    import re

    src = inspect.getsource(storage.fetch_signal_feed_rows)
    for sub in re.findall(r"\(\s*SELECT .*?LIMIT 1\s*\)", src, flags=re.S):
        order_by = sub.split("ORDER BY", 1)[1] if "ORDER BY" in sub else ""
        assert not re.search(r"\bpos\.", order_by), sub


def test_signal_feed_rows_with_position_and_orders(tmp_path: Path) -> None:
    conn = _conn(tmp_path)
    conn.execute(
        "INSERT INTO processed_signals(id, last_status, symbol, side, first_seen_at, last_seen_at) "
        "VALUES ('s1', 'open', 'BTC/USDT', 'long', '2026-12-01T00:00:00+00:00', '2026-12-01T00:00:00+00:00')"  # noqa: E501
    )
    conn.commit()
    storage.upsert_position(
        conn,
        signal_id="s1",
        symbol="BTC/USDT",
        side="long",
        qty=1.0,
        entry_price=100.0,
        status="closed",
        has_stop=False,
    )
    for cid, leg, status in (("e1", "entry", "filled"), ("x1", "sl", "open")):
        storage.upsert_order(
            conn,
            client_order_id=cid,
            exchange_order_id=None,
            signal_id="s1",
            leg=leg,
            symbol="BTC/USDT",
            side="buy",
            status=status,
            qty=1.0,
            filled=1.0,
            price=100.0,
        )
    rows = storage.fetch_signal_feed_rows(conn, limit=10)
    assert len(rows) == 1
    assert rows[0]["pos_status"] == "closed"
    # Position not open: the entry order is preferred over the leftover SL leg.
    assert rows[0]["order_status"] == "filled"
    conn.close()


def test_unknown_persisted_kill_reason_does_not_crash(tmp_path: Path) -> None:
    conn = _conn(tmp_path)
    storage.save_risk_state(conn, storage.PersistedRiskState(killed=True, reason="legacy_bogus"))
    guard = RiskGuard(conn, RiskConfig())
    assert guard.state.killed is True
    assert guard.state.reason == KillReason.manual
    conn.close()


def test_guardian_fetch_error_is_not_treated_as_sl_removed(tmp_path: Path) -> None:
    from signalpilot.execution.guardian import detect_manual_sl_removal

    conn = _conn(tmp_path)
    storage.upsert_position(
        conn,
        signal_id="g1",
        symbol="BTC/USDT",
        side="long",
        qty=1.0,
        entry_price=100.0,
        status="protected",
        has_stop=True,
    )
    storage.upsert_order(
        conn,
        client_order_id="g1-sl",
        exchange_order_id="ex1",
        signal_id="g1",
        leg="sl",
        symbol="BTC/USDT",
        side="sell",
        status="open",
        qty=1.0,
        filled=0.0,
        price=95.0,
    )

    class _Flaky:
        def supports_client_order_id(self) -> bool:
            return True

        def fetch_order(self, oid: str, sym: str | None, *, client_order_id: str | None) -> dict:
            raise TimeoutError("exchange timeout")

    report = detect_manual_sl_removal(conn, _Flaky())
    assert report.unprotected == []
    pos = storage.get_position(conn, "g1")
    assert pos is not None and pos["has_stop"]
    conn.close()


def test_queue_claim_is_conditional(tmp_path: Path) -> None:
    conn = _conn(tmp_path)
    conn.execute(
        "INSERT INTO signal_queue(signal_id, idempotency_key, payload_json, received_at, updated_at) "  # noqa: E501
        "VALUES ('q1', 'idem-q1', '{}', '2026-12-01', '2026-12-01')"
    )
    conn.commit()
    first = storage.claim_next_queue_row(conn)
    assert first is not None and first["signal_id"] == "q1"
    assert storage.claim_next_queue_row(conn) is None
    conn.close()
