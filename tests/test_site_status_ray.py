"""RAY regression: local TP close must not swallow a later site close."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from signalpilot.execution.close_mirror import SiteCloseMirror, get_row
from signalpilot.execution.manager import ExecutionManager
from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel, material_hash
from signalpilot.signals.poller import SignalPoller
from signalpilot.storage import db as storage
from tests.test_close_mirror import Clock, FakeAdapter, FakeMtb, _cfg


def _ray_open(**extra: Any) -> NormalizedSignal:
    raw = {
        "id": "e0a5d925",
        "symbol": "RAY/USDT",
        "side": "long",
        "entry": 1.2,
        "sl": 1.1,
        "tps": [
            {"id": "tp1", "price": 1.3, "portion": 1.0},
            {"id": "tp2", "price": 1.35, "portion": 0.333},
            {"id": "tp3", "price": 1.4, "portion": 0.333},
        ],
        "status": "open",
        "channel": "live",
        "updated_at": "2026-12-03T05:50:00+00:00",
        **extra,
    }
    return NormalizedSignal(
        id="e0a5d925",
        symbol="RAYUSDT",
        side="long",
        entry=1.2,
        sl=1.1,
        tps=[
            TakeProfitLevel(price=1.3, portion=1.0, id="tp1"),
            TakeProfitLevel(price=1.35, portion=0.333, id="tp2"),
            TakeProfitLevel(price=1.4, portion=0.333, id="tp3"),
        ],
        status="open",
        channel="live",
        updated_at=datetime(2026, 12, 3, 5, 50, tzinfo=UTC),
        raw=raw,
    )


def _ray_closed() -> NormalizedSignal:
    open_sig = _ray_open()
    raw = dict(open_sig.raw)
    raw.update(
        {
            "status": "closed",
            "close_reason": "tp1",
            "close_price": 1.3,
            "closed_at": "2026-12-03T10:47:53+00:00",
            "updated_at": "2026-12-03T10:47:53+00:00",
            "tps": [
                {"id": "tp1", "price": 1.3, "portion": 1.0, "hit_at": "2026-12-03T10:47:53+00:00"},
                {"id": "tp2", "price": 1.35, "portion": 0.333},
                {"id": "tp3", "price": 1.4, "portion": 0.333},
            ],
        }
    )
    return open_sig.model_copy(
        update={
            "status": "closed",
            "close_reason": "tp1",
            "close_price": 1.3,
            "closed_at": datetime(2026, 12, 3, 10, 47, 53, tzinfo=UTC),
            "updated_at": datetime(2026, 12, 3, 10, 47, 53, tzinfo=UTC),
            "tps": [
                TakeProfitLevel(
                    price=1.3,
                    portion=1.0,
                    id="tp1",
                    hit_at=datetime(2026, 12, 3, 10, 47, 53, tzinfo=UTC),
                ),
                TakeProfitLevel(price=1.35, portion=0.333, id="tp2"),
                TakeProfitLevel(price=1.4, portion=0.333, id="tp3"),
            ],
            "raw": raw,
        }
    )


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    monkeypatch.chdir(tmp_path)
    cfg = _cfg(tmp_path, close_confirm_polls=1)
    conn = storage.connect(tmp_path / "ray.db")
    storage.init_schema(conn)
    ad = FakeAdapter()
    mgr = ExecutionManager(cfg, ad, conn)
    mgr.start()
    mgr.mark_reconciled()
    events: list[Any] = []
    poller = SignalPoller(None, conn, cfg, on_event=events.append)  # type: ignore[arg-type]
    poller.refresh_truncated = False
    return mgr, ad, conn, poller, events, cfg


def test_ray_local_tp_then_site_close_emits_and_mirrors(env) -> None:  # type: ignore[no-untyped-def]
    """Reproduce e0a5d925: TP1 fills locally at 05:58; site close at 10:47 must emit once."""
    mgr, ad, conn, poller, events, cfg = env
    opened = _ray_open()
    assert [e.kind for e in poller.process_signal(opened)] == ["SignalOpened"]
    row = storage.get_processed(conn, opened.id)
    assert row is not None
    assert row.site_status == "open"
    assert row.last_status == "open"

    # Local TP1 fills the whole position (legacy_single_tp semantics).
    storage.upsert_position(
        conn,
        signal_id=opened.id,
        symbol="RAY/USDT",
        side="long",
        qty=0.0,
        entry_price=1.2,
        status="closed",
        has_stop=False,
    )
    storage.mark_signal_locally_closed(conn, opened.id)
    after_local = storage.get_processed(conn, opened.id)
    assert after_local is not None
    assert after_local.locally_closed is True
    assert after_local.site_status == "open"  # site not overwritten
    assert after_local.last_status == "closed"  # panel must not look live

    # Site still reports open briefly — no reopen, no feed bump.
    events.clear()
    assert poller.process_signal(_ray_open(updated_at="2026-12-03T06:00:00+00:00")) == []
    still = storage.get_processed(conn, opened.id)
    assert still is not None and still.site_status == "open" and still.locally_closed is True

    # Later poll delivers explicit site close (same path as only_open=false&updated_since).
    events.clear()
    closed_events = poller.process_signal(_ray_closed())
    assert [e.kind for e in closed_events] == ["SignalClosed"]
    site_row = storage.get_processed(conn, opened.id)
    assert site_row is not None
    assert site_row.site_status == "closed"
    assert site_row.locally_closed is True

    clock = Clock()
    mtb = FakeMtb()
    mtb.status[opened.id] = "closed"
    mirror = SiteCloseMirror(mgr, client=mtb, clock=clock, notify=None)
    observed = mirror.observe(closed_events[0].signal)
    assert observed["action"] in ("recorded_no_exposure", "watching", "confirmed", "done")
    row_m = get_row(conn, opened.id)
    assert row_m is not None
    assert row_m["site_status"] == "closed"
    assert row_m["close_reason"] == "tp1"
    assert row_m["state"] in ("done", "confirmed", "watching", "dry_run")
    # No flatten needed — already flat locally (RAY path = no_exposure).
    if observed["action"] == "recorded_no_exposure":
        assert row_m["result"] == "no_exposure"
        assert ad.creates() == []


def test_site_status_migration_and_quiet_same_close(env) -> None:  # type: ignore[no-untyped-def]
    mgr, _ad, conn, poller, events, _cfg = env
    poller.process_signal(_ray_open())
    poller.process_signal(_ray_closed())
    events.clear()
    assert poller.process_signal(_ray_closed()) == []
    assert storage.get_processed(conn, "e0a5d925").site_status == "closed"


def test_material_hash_ignores_updated_at_only() -> None:
    a = _ray_open(updated_at="2026-12-03T05:50:00+00:00", rank=1)
    b = _ray_open(updated_at="2026-12-03T06:50:00+00:00", rank=9)
    assert material_hash(a.raw) == material_hash(b.raw)
    assert a.raw_hash() == b.raw_hash()
    c = _ray_closed()
    assert c.raw_hash() != a.raw_hash()
