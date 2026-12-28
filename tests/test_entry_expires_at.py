"""Regressions: respect signal entry_expires_at and never score unfilled expiry."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from signalpilot.config import load_config
from signalpilot.execution.fill_monitor import FillMonitor
from signalpilot.execution.manager import ExecutionManager
from signalpilot.gui.account_feed import build_signal_cards, classify_outcome
from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel, normalize_signal
from signalpilot.storage import db as storage


class FakeAdapter:
    def __init__(self, orders: dict[str, dict[str, Any]] | None = None) -> None:
        self.orders = dict(orders or {})
        self.position: dict[str, Any] | None = {"contracts": 0.0}
        self.calls: list[str] = []
        self.cancel_fails = False
        self.confirm_unknown = False
        self._fail_next_fetch = False
        self.confirm_filled_zero = False

    def supports_client_order_id(self) -> bool:
        return True

    def fetch_order(
        self, oid: str, symbol: str | None = None, *, client_order_id: str | None = None
    ):
        self.calls.append(f"fetch:{client_order_id}")
        if self._fail_next_fetch:
            self._fail_next_fetch = False
            return None
        remote = self.orders.get(client_order_id or "")
        if remote is None:
            return None
        out = dict(remote)
        if self.confirm_filled_zero and any(c.startswith("cancel:") for c in self.calls):
            out["filled"] = 0.0
        return out

    def fetch_position(self, symbol: str):
        return self.position

    def fetch_open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        return []

    def cancel_order(self, oid, symbol=None, **kw):  # type: ignore[no-untyped-def]
        cid = kw.get("client_order_id")
        self.calls.append(f"cancel:{cid}")
        if self.cancel_fails:
            raise RuntimeError("cancel failed")
        if cid and cid in self.orders:
            prev = dict(self.orders[cid])
            prev["status"] = "cancelled"
            self.orders[cid] = prev
        if self.confirm_unknown:
            self._fail_next_fetch = True
        return {}


def _cfg(tmp_path: Path, *, timeout: int = 1800):
    return load_config(
        overrides={
            "mode": "paper",
            "data_dir": str(tmp_path / "data"),
            "recovery": {"block_entries_until_reconciled": False},
            "entry": {"unfilled_timeout_seconds": timeout},
        }
    )


def _signal(
    sid: str,
    *,
    expires_at: datetime | None = None,
    entry_expires_at: datetime | None = None,
) -> NormalizedSignal:
    return NormalizedSignal(
        id=sid,
        symbol="ETH/USDT",
        side="long",
        entry=1600.0,
        sl=1580.0,
        tps=[TakeProfitLevel(price=1610.0)],
        status="open",
        created_at=datetime.now(UTC) - timedelta(hours=1),
        expires_at=expires_at,
        entry_expires_at=entry_expires_at,
        raw={"id": sid},
    )


def _queue_signal(conn, signal: NormalizedSignal) -> None:
    now = datetime.now(UTC).isoformat()
    conn.execute(
        """
        INSERT INTO signal_queue (
            signal_id, idempotency_key, payload_json, status, expires_at,
            received_at, updated_at
        ) VALUES (?, ?, ?, 'done', ?, ?, ?)
        """,
        (
            signal.id,
            signal.id,
            signal.model_dump_json(),
            (signal.entry_expires_at or signal.expires_at or datetime.now(UTC)).isoformat(),
            now,
            now,
        ),
    )
    storage.upsert_processed(
        conn,
        signal_id=signal.id,
        status="open",
        raw_hash="h",
        symbol=signal.symbol,
        side=signal.side,
    )
    deadline = signal.entry_expires_at or signal.expires_at
    if deadline is not None:
        storage.set_processed_entry_expires_at(conn, signal.id, deadline.isoformat())
    conn.commit()


def _resting_entry(conn, sid: str, *, age_s: int, cid: str = "eth-entry") -> None:
    old = (datetime.now(UTC) - timedelta(seconds=age_s)).isoformat()
    conn.execute(
        """
        INSERT INTO orders (
            client_order_id, exchange_order_id, signal_id, leg, symbol, side,
            status, qty, filled, price, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (cid, "ex-" + cid, sid, "entry", "ETH/USDT", "buy", "open", 1.0, 0.0, 1600.0, old, old),
    )
    conn.commit()


def _env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, timeout: int = 1800):
    monkeypatch.chdir(tmp_path)
    cfg = _cfg(tmp_path, timeout=timeout)
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    ad = FakeAdapter({"eth-entry": {"status": "open", "filled": 0.0}})
    mgr = ExecutionManager(cfg, ad, conn)
    mgr.start()
    return mgr, ad, conn


def test_normalize_reads_entry_expiration_aliases() -> None:
    sig = normalize_signal(
        {
            "id": "aa02790f",
            "symbol": "ETH/USDT",
            "side": "long",
            "entry": 1600,
            "sl": 1580,
            "tp": 1610,
            "expires_at": "2026-12-27T06:06:18Z",
            "entry_expiration": "2026-12-27T06:06:18Z",
        }
    )
    assert sig is not None
    assert sig.expires_at is not None
    assert sig.entry_expires_at is not None
    assert sig.entry_expires_at == sig.expires_at


def test_worker_keeps_limit_past_1800s_until_signal_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr, ad, conn = _env(tmp_path, monkeypatch, timeout=1800)
    sid = "aa02790f"
    deadline = datetime.now(UTC) + timedelta(hours=12)
    _queue_signal(conn, _signal(sid, expires_at=deadline, entry_expires_at=deadline))
    _resting_entry(conn, sid, age_s=1814)
    FillMonitor(mgr, interval_s=10, max_lookups=5).run_once()
    row = storage.get_order_by_client_id(conn, "eth-entry")
    assert row is not None
    assert str(row["status"]).lower() == "open"
    assert "cancel:eth-entry" not in ad.calls
    processed = storage.get_processed(conn, sid)
    assert processed is not None
    assert processed.locally_closed is False
    assert processed.filled_at is None


def test_worker_expires_when_entry_expires_at_passed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr, ad, conn = _env(tmp_path, monkeypatch, timeout=1800)
    sid = "df41ff92"
    deadline = datetime.now(UTC) - timedelta(seconds=5)
    _queue_signal(conn, _signal(sid, expires_at=deadline, entry_expires_at=deadline))
    _resting_entry(conn, sid, age_s=120)
    FillMonitor(mgr, interval_s=10, max_lookups=5).run_once()
    row = storage.get_order_by_client_id(conn, "eth-entry")
    assert row is not None
    assert str(row["status"]).lower() == "cancelled"
    processed = storage.get_processed(conn, sid)
    assert processed is not None
    assert processed.locally_closed is True
    assert processed.local_close_reason == "entry_expired"
    assert processed.filled_at is None
    pending = storage.list_pending_feedback(conn)
    assert any(r["event_type"] == "ENTRY_EXPIRED" for r in pending)


def test_deadline_survives_restart_from_processed_column(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr, ad, conn = _env(tmp_path, monkeypatch, timeout=1800)
    sid = "restart1"
    deadline = datetime.now(UTC) + timedelta(hours=6)
    storage.upsert_processed(
        conn, signal_id=sid, status="open", raw_hash="h", symbol="ETH/USDT", side="long"
    )
    storage.set_processed_entry_expires_at(conn, sid, deadline.isoformat())
    _resting_entry(conn, sid, age_s=2000)
    FillMonitor(mgr, interval_s=10, max_lookups=5).run_once()
    row = storage.get_order_by_client_id(conn, "eth-entry")
    assert row is not None
    assert str(row["status"]).lower() == "open"
    assert "cancel:eth-entry" not in ad.calls


def test_unknown_confirm_does_not_mark_unfilled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr, ad, conn = _env(tmp_path, monkeypatch, timeout=30)
    sid = "unknown1"
    _queue_signal(conn, _signal(sid, expires_at=datetime.now(UTC) - timedelta(seconds=1)))
    _resting_entry(conn, sid, age_s=120)
    ad.confirm_unknown = True
    FillMonitor(mgr, interval_s=10, max_lookups=5).run_once()
    row = storage.get_order_by_client_id(conn, "eth-entry")
    assert row is not None
    assert str(row["status"]).lower() == "open"
    processed = storage.get_processed(conn, sid)
    assert processed is not None
    assert processed.local_close_reason is None


def test_partial_fill_is_not_reported_unfilled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr, ad, conn = _env(tmp_path, monkeypatch, timeout=30)
    sid = "partial1"
    deadline = datetime.now(UTC) - timedelta(seconds=1)
    _queue_signal(conn, _signal(sid, expires_at=deadline))
    _resting_entry(conn, sid, age_s=120)
    ad.orders["eth-entry"] = {"status": "open", "filled": 0.4, "average": 1600.0}
    FillMonitor(mgr, interval_s=10, max_lookups=8).run_once()
    processed = storage.get_processed(conn, sid)
    assert processed is not None
    assert processed.filled_at is not None
    assert processed.local_close_reason != "entry_expired"
    pending = storage.list_pending_feedback(conn)
    assert not any(r["event_type"] == "ENTRY_EXPIRED" for r in pending)


def test_unfilled_entry_expired_never_scored_win_or_tp1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr, ad, conn = _env(tmp_path, monkeypatch, timeout=30)
    sid = "score1"
    deadline = datetime.now(UTC) - timedelta(seconds=1)
    sig = _signal(sid, expires_at=deadline)
    sig = sig.model_copy(
        update={
            "close_reason": "tp1",
            "tp_hits": 1,
            "realized_r": 0.647,
            "raw": {
                "id": sid,
                "close_reason": "tp1",
                "tp_hits": 1,
                "realized_r": 0.647,
                "result_R": 0.647,
            },
        }
    )
    _queue_signal(conn, sig)
    _resting_entry(conn, sid, age_s=90)
    FillMonitor(mgr, interval_s=10, max_lookups=5).run_once()
    rows = storage.fetch_signal_feed_rows(conn, limit=5)
    assert rows
    outcome, reason = classify_outcome(rows[0])
    assert outcome == "skipped"
    assert reason == "entry_expired"
    cards = build_signal_cards(conn, limit=5)
    card = next(c for c in cards if c["signal_id"] == sid)
    assert card["outcome"] == "skipped"
    assert card["close_reason"] == "entry_expired"
    assert card["reason_code"] == "entry_expired"
    processed = storage.get_processed(conn, sid)
    assert processed is not None
    assert processed.filled_at is None


def test_unknown_confirm_retry_records_unfilled_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr, ad, conn = _env(tmp_path, monkeypatch, timeout=30)
    sid = "unknown2"
    _queue_signal(conn, _signal(sid, expires_at=datetime.now(UTC) - timedelta(seconds=1)))
    _resting_entry(conn, sid, age_s=120)
    ad.confirm_unknown = True
    mon = FillMonitor(mgr, interval_s=10, max_lookups=5)
    mon.run_once()
    row = storage.get_order_by_client_id(conn, "eth-entry")
    assert row is not None
    assert str(row["status"]).lower() == "open"
    ad.confirm_unknown = False
    mon.run_once()
    processed = storage.get_processed(conn, sid)
    assert processed is not None
    assert processed.local_close_reason == "entry_expired"
    assert processed.filled_at is None
    pending = storage.list_pending_feedback(conn)
    assert any(r["event_type"] == "ENTRY_EXPIRED" for r in pending)


def test_post_cancel_zero_fill_keeps_known_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr, ad, conn = _env(tmp_path, monkeypatch, timeout=30)
    sid = "keepfill"
    deadline = datetime.now(UTC) - timedelta(seconds=1)
    _queue_signal(conn, _signal(sid, expires_at=deadline))
    _resting_entry(conn, sid, age_s=120)
    conn.execute("UPDATE orders SET filled = 0.4 WHERE client_order_id = 'eth-entry'")
    conn.commit()
    ad.orders["eth-entry"] = {"status": "open", "filled": 0.4, "average": 1600.0}
    ad.confirm_filled_zero = True
    FillMonitor(mgr, interval_s=10, max_lookups=8).run_once()
    processed = storage.get_processed(conn, sid)
    assert processed is not None
    assert processed.filled_at is not None
    assert processed.local_close_reason != "entry_expired"
    row = storage.get_order_by_client_id(conn, "eth-entry")
    assert row is not None
    assert float(row["filled"]) == 0.4


def test_updated_processed_deadline_overrides_stale_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr, ad, conn = _env(tmp_path, monkeypatch, timeout=1800)
    sid = "deadline2"
    old = datetime.now(UTC) - timedelta(minutes=1)
    new = datetime.now(UTC) + timedelta(hours=6)
    _queue_signal(conn, _signal(sid, expires_at=old, entry_expires_at=old))
    storage.set_processed_entry_expires_at(conn, sid, new.isoformat())
    _resting_entry(conn, sid, age_s=2000)
    FillMonitor(mgr, interval_s=10, max_lookups=5).run_once()
    row = storage.get_order_by_client_id(conn, "eth-entry")
    assert row is not None
    assert str(row["status"]).lower() == "open"
    assert "cancel:eth-entry" not in ad.calls


def test_legacy_filled_card_keeps_tp1_without_filled_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    conn = storage.connect(tmp_path / "legacy.db")
    storage.init_schema(conn)
    sid = "legacy1"
    storage.upsert_processed(
        conn, signal_id=sid, status="closed", raw_hash="h", symbol="ETH/USDT", side="long"
    )
    storage.upsert_position(
        conn,
        signal_id=sid,
        symbol="ETH/USDT",
        side="long",
        qty=0.0,
        entry_price=1600.0,
        status="closed",
        has_stop=False,
    )
    now = datetime.now(UTC).isoformat()
    conn.execute(
        """
        INSERT INTO signal_queue (
            signal_id, idempotency_key, payload_json, status, received_at, updated_at
        ) VALUES (?, ?, ?, 'done', ?, ?)
        """,
        (
            sid,
            sid,
            '{"id":"legacy1","close_reason":"tp1","tp_hits":1,"realized_r":0.647}',
            now,
            now,
        ),
    )
    conn.commit()
    cards = build_signal_cards(conn, limit=5)
    card = next(c for c in cards if c["signal_id"] == sid)
    assert card["close_reason"] == "tp1"


def test_order_filled_feedback_once_and_after_protect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr, ad, conn = _env(tmp_path, monkeypatch, timeout=1800)
    sid = "fillonce"
    deadline = datetime.now(UTC) + timedelta(hours=6)
    _queue_signal(conn, _signal(sid, expires_at=deadline))
    _resting_entry(conn, sid, age_s=30)
    ad.orders["eth-entry"] = {"status": "open", "filled": 0.4, "average": 1600.0}
    calls: list[str] = []
    orig = mgr.protect_entry_fill

    def wrapped(signal_id, symbol, total_filled, entry_avg):
        calls.append("protect")
        if len(calls) == 1:
            pending_now = [r["event_type"] for r in storage.list_pending_feedback(conn)]
            assert "ORDER_FILLED" not in pending_now
        return orig(signal_id, symbol, total_filled, entry_avg)

    mgr.protect_entry_fill = wrapped  # type: ignore[method-assign]
    mon = FillMonitor(mgr, interval_s=10, max_lookups=5)
    mon.run_once()
    assert calls[0] == "protect"
    pending = [r["event_type"] for r in storage.list_pending_feedback(conn)]
    assert pending.count("ORDER_FILLED") == 1
    mon.run_once()
    pending = [r["event_type"] for r in storage.list_pending_feedback(conn)]
    assert pending.count("ORDER_FILLED") == 1


def test_feedback_error_does_not_block_protect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr, ad, conn = _env(tmp_path, monkeypatch, timeout=1800)
    sid = "fillsafe"
    _queue_signal(conn, _signal(sid, expires_at=datetime.now(UTC) + timedelta(hours=6)))
    _resting_entry(conn, sid, age_s=30)
    ad.orders["eth-entry"] = {"status": "closed", "filled": 1.0, "average": 1600.0}
    monkeypatch.setattr(
        "signalpilot.execution.manager.record_event",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("feedback down")),
    )
    FillMonitor(mgr, interval_s=10, max_lookups=5).run_once()
    pos = storage.get_position(conn, sid)
    assert pos is not None
    assert float(pos["qty"]) == 1.0
