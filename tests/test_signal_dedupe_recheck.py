"""Same signal must not be re-queued every poll; price/funds re-checks are paced."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from signalpilot.config import load_config
from signalpilot.execution import entry_retry
from signalpilot.execution.manager import ExecutionManager
from signalpilot.signals.gateway import idempotency_key_for
from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel
from signalpilot.signals.poller import SignalPoller
from signalpilot.storage import db as storage


def _sig(updated: str = "2026-12-02T10:00:00+00:00", entry: float = 100.0, **raw_extra: Any):
    raw = {"id": "d1", "symbol": "DOGE/USDT", "side": "long", "entry": entry, "sl": 95.0,
           "tps": [{"price": 105.0}], "status": "open", "updated_at": updated, **raw_extra}
    return NormalizedSignal(id="d1", symbol="DOGEUSDT", side="long", entry=entry, sl=95.0,
                            tps=[TakeProfitLevel(price=105.0)], status="open",
                            created_at=datetime.now(UTC), raw=raw)


class _NoAdapter:
    def load_markets(self) -> dict:
        return {}

    def supports_client_order_id(self) -> bool:
        return True


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    monkeypatch.chdir(tmp_path)
    cfg = load_config(overrides={
        "mode": "paper", "data_dir": str(tmp_path / "data"),
        "exchange": {"market_type": "usdt_swap"},
        "recovery": {"block_entries_until_reconciled": False},
    })
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    mgr = ExecutionManager(cfg, _NoAdapter(), conn)
    clock = {"t": datetime(2026, 12, 2, 10, 0, tzinfo=UTC)}
    monkeypatch.setattr(entry_retry, "_now", lambda: clock["t"])
    events: list[Any] = []
    poller = SignalPoller(None, conn, cfg, on_event=events.append)  # type: ignore[arg-type]
    poller.refresh_truncated = False
    return mgr, poller, events, clock


def _queue_rows(mgr: ExecutionManager) -> list[tuple[str, str]]:
    return [(r[0], r[1]) for r in mgr.conn.execute(
        "SELECT idempotency_key, status FROM signal_queue ORDER BY id").fetchall()]


def _reject(mgr: ExecutionManager, sig: NormalizedSignal, reason: str) -> None:
    mgr._finalize_entry_attempt(sig, {"ok": False, "reason": reason})


def test_volatile_fields_do_not_change_hash_or_key() -> None:
    a = _sig("2026-12-02T10:00:00+00:00", rank=3, planned_rr=2.1)
    b = _sig("2026-12-02T10:00:15+00:00", rank=5, planned_rr=2.4)
    assert a.raw_hash() == b.raw_hash()
    assert idempotency_key_for(a) == idempotency_key_for(b)
    c = _sig(entry=101.0)
    assert c.raw_hash() != a.raw_hash()


def test_after_max_age_not_near_does_not_recheck_on_poll(env) -> None:  # type: ignore[no-untyped-def]
    mgr, poller, events, clock = env
    poller.process_signal(_sig())
    assert [e.kind for e in events] == ["SignalOpened"]
    _reject(mgr, _sig(), "price_not_near_entry_after_max_age")
    assert _queue_rows(mgr)[0][1] == "rejected"
    clock["t"] += timedelta(minutes=30)
    poller.process_signal(_sig("2026-12-02T10:30:00+00:00"))
    assert len(events) == 1
    assert _queue_rows(mgr)[0][1] == "rejected"


def test_near_entry_before_max_age_still_paced(env) -> None:  # type: ignore[no-untyped-def]
    mgr, poller, events, clock = env
    poller.process_signal(_sig())
    _reject(mgr, _sig(), "price_not_near_entry")
    assert len(_queue_rows(mgr)) == 1
    for i in range(1, 3):
        clock["t"] += timedelta(seconds=15) if i == 1 else timedelta(seconds=5)
        poller.process_signal(_sig(f"2026-12-02T10:00:{i:02d}+00:00"))
    assert len(events) == 1
    clock["t"] += timedelta(seconds=15)
    poller.process_signal(_sig("2026-12-02T10:00:40+00:00"))
    assert [e.kind for e in events] == ["SignalOpened", "SignalOpened"]
    rows = _queue_rows(mgr)
    assert len(rows) == 1 and rows[0][1] == "pending"
    mgr._finalize_entry_attempt(_sig(), {"ok": True})
    assert _queue_rows(mgr) == [(rows[0][0], "done")]


def test_repeated_skip_reason_is_logged_once(env) -> None:  # type: ignore[no-untyped-def]
    mgr, poller, events, clock = env
    poller.process_signal(_sig())
    for _ in range(3):
        _reject(mgr, _sig(), "price_not_near_entry_after_max_age")
    n = mgr.conn.execute(
        "SELECT COUNT(*) FROM exchange_order_events WHERE intent = 'skip'").fetchone()[0]
    assert n == 1


def test_balance_insufficient_backs_off_exponentially(env) -> None:  # type: ignore[no-untyped-def]
    mgr, poller, events, clock = env
    reason = "create_order:KuCoin API 200004: Balance insufficient!"
    assert entry_retry.recheck_policy(reason) == "funds"
    poller.process_signal(_sig())
    _reject(mgr, _sig(), reason)
    waits = [entry_retry.record_block(mgr.conn, "d1", reason) for _ in range(6)]
    assert waits[:3] == [120.0, 240.0, 480.0] and waits[-1] == 1800.0
    clock["t"] += timedelta(seconds=60)
    poller.process_signal(_sig("2026-12-02T10:01:00+00:00"))
    assert len(events) == 1  # still backing off: no order attempt
    assert len(_queue_rows(mgr)) == 1


def test_material_change_rechecks_immediately(env) -> None:  # type: ignore[no-untyped-def]
    mgr, poller, events, clock = env
    poller.process_signal(_sig())
    _reject(mgr, _sig(), "price_not_near_entry_after_max_age")
    poller.process_signal(_sig(entry=100.5))  # site moved the entry
    assert [e.kind for e in events][-1] == "SignalOpened"
    assert len(_queue_rows(mgr)) == 2


def test_permanent_reject_stays_sticky(env) -> None:  # type: ignore[no-untyped-def]
    mgr, poller, events, clock = env
    poller.process_signal(_sig())
    _reject(mgr, _sig(), "definite_venue_reject")
    clock["t"] += timedelta(hours=1)
    poller.process_signal(_sig("2026-12-02T11:00:00+00:00"))
    assert len(events) == 1 and len(_queue_rows(mgr)) == 1
