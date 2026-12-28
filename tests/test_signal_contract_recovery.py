"""Section 3: MTB signal contract, sticky risk skips, and recovery safety."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from signalpilot.config import SignalsFilterConfig, load_config
from signalpilot.exchange.paper import PaperBroker
from signalpilot.execution.manager import ExecutionManager
from signalpilot.execution.reconciler import LifecycleReconciler
from signalpilot.signals.client import MtbClient, MtbRateLimitError
from signalpilot.signals.models import (
    NormalizedSignal,
    SignalListPage,
    TakeProfitLevel,
    normalize_signal,
)
from signalpilot.signals.poller import SignalPoller
from signalpilot.storage import db as storage

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "mtb_recorded_signals.jsonl"
BASE = "https://mytraderbot.online/api/v1"


def _recorded() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with FIXTURE.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def _client() -> MtbClient:
    return MtbClient(base_url=BASE, api_key="mtb_live_test", rate_limit_per_minute=60)


def _sig(sid: str = "sig1", **kw: Any) -> NormalizedSignal:
    now = datetime.now(UTC)
    base: dict[str, Any] = {
        "id": sid,
        "symbol": "BTC/USDT",
        "side": "long",
        "entry": 100.0,
        "sl": 95.0,
        "initial_sl": 95.0,
        "tps": [TakeProfitLevel(price=105.0), TakeProfitLevel(price=110.0)],
        "status": "open",
        "channel": "live",
        "market_type": "spot",
        "created_at": now,
        "updated_at": now,
        "raw": {
            "id": sid,
            "symbol": "BTC/USDT",
            "side": "long",
            "entry": 100.0,
            "sl": 95.0,
            "status": "open",
            "channel": "live",
            "market_type": "spot",
            "tps": [{"price": 105.0}, {"price": 110.0}],
        },
    }
    raw_extra = kw.pop("raw", None)
    base.update(kw)
    if raw_extra:
        merged = dict(base["raw"])
        merged.update(raw_extra)
        base["raw"] = merged
    else:
        base["raw"] = {**base["raw"], "id": base["id"], "status": base["status"]}
        if base.get("sl") is not None:
            base["raw"]["sl"] = base["sl"]
        if base.get("revision") is not None:
            base["raw"]["revision"] = base["revision"]
        if base.get("remaining_size") is not None:
            base["raw"]["remaining_size"] = base["remaining_size"]
    return NormalizedSignal(**base)


def _paper_mgr(tmp_path: Path, **overrides: Any) -> tuple[ExecutionManager, PaperBroker, Any]:
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    cfg_over: dict[str, Any] = {
        "mode": "paper",
        "data_dir": str(tmp_path / "data"),
        "exchange": {"name": "kucoin", "market_type": "spot"},
        "recovery": {"block_entries_until_reconciled": False},
        "signals": {"follow_api": False, "max_age_seconds": 0},
        "risk": {
            "max_concurrent_positions": 10,
            "max_positions_per_symbol": 5,
            "max_portfolio_risk_pct": 50.0,
        },
    }
    cfg_over.update(overrides)
    cfg = load_config(overrides=cfg_over)
    broker = PaperBroker(starting_balance_usdt=10_000.0)
    broker.connect()
    broker.seed_market("BTC/USDT", min_cost=1.0)
    broker.set_ticker("BTC/USDT", last=100.0)
    mgr = ExecutionManager(cfg, broker, conn)
    mgr.mark_reconciled()
    mgr.start()
    return mgr, broker, conn


class _FakeMtb:
    def __init__(self, pages: list[SignalListPage] | None = None) -> None:
        self.pages = pages or []
        self.by_id: dict[str, NormalizedSignal] = {}

    def iter_signal_pages(self, **kw: Any) -> list[SignalListPage]:  # noqa: ARG002
        return self.pages

    def get_signal(self, sid: str) -> NormalizedSignal:
        return self.by_id[sid]


# --- ingestion contract -------------------------------------------------------


@respx.mock
def test_pagination_follows_cursor_until_has_more_false() -> None:
    route = respx.get(f"{BASE}/ext/signals")
    route.side_effect = [
        httpx.Response(
            200,
            json={
                "items": [{"id": "a", "symbol": "BTCUSDT", "side": "long", "sl": 1, "tp": 2}],
                "next_cursor": "c2",
                "has_more": True,
            },
        ),
        httpx.Response(
            200,
            json={
                "items": [{"id": "b", "symbol": "ETHUSDT", "side": "short", "sl": 3, "tp": 1}],
                "next_cursor": None,
                "has_more": False,
            },
        ),
    ]
    client = _client()
    pages = client.iter_signal_pages(limit=1)
    ids = [s.id for page in pages for s in page.items]
    assert ids == ["a", "b"]
    assert "cursor=c2" in str(route.calls[1].request.url)
    client.close()


def test_stable_ids_drop_rows_without_id() -> None:
    assert normalize_signal({"symbol": "BTCUSDT", "side": "long"}) is None
    sig = normalize_signal({"id": "stable-1", "symbol": "BTCUSDT", "side": "long"})
    assert sig is not None and sig.id == "stable-1"


def test_duplicate_payloads_do_not_reemit(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "d.db")
    storage.init_schema(conn)
    poller = SignalPoller(
        _FakeMtb(),
        conn,
        SignalsFilterConfig(max_age_seconds=0),
        refresh_truncated=False,
        poll_regime=False,
    )
    sig = _sig("dup1")
    first = poller.process_signal(sig)
    second = poller.process_signal(sig)
    assert [e.kind for e in first] == ["SignalOpened"]
    assert second == []
    conn.close()


@respx.mock
def test_updated_since_ties_keep_both_ids(tmp_path: Path) -> None:
    ts = "2026-12-01T10:00:00+00:00"
    payload = {
        "items": [
            {
                "id": "tie-a",
                "symbol": "BTC/USDT",
                "side": "long",
                "entry": 100,
                "sl": 90,
                "tps": [{"price": 110}],
                "status": "open",
                "channel": "live",
                "updated_at": ts,
            },
            {
                "id": "tie-b",
                "symbol": "ETH/USDT",
                "side": "short",
                "entry": 100,
                "sl": 110,
                "tps": [{"price": 90}],
                "status": "open",
                "channel": "live",
                "updated_at": ts,
            },
        ],
        "has_more": False,
        "server_time": ts,
    }
    respx.get(f"{BASE}/ext/signals").mock(return_value=httpx.Response(200, json=payload))
    conn = storage.connect(tmp_path / "ties.db")
    client = _client()
    poller = SignalPoller(
        client,
        conn,
        SignalsFilterConfig(max_age_seconds=0, infer_close_when_missing=False),
        refresh_truncated=False,
        incremental=True,
        poll_regime=False,
    )
    events = poller.poll_once()
    opened = {e.signal.id for e in events if e.kind == "SignalOpened"}
    assert opened == {"tie-a", "tie-b"}
    client.close()
    conn.close()


def test_revision_ordering_drops_stale_update(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "rev.db")
    storage.init_schema(conn)
    poller = SignalPoller(
        _FakeMtb(),
        conn,
        SignalsFilterConfig(max_age_seconds=0),
        refresh_truncated=False,
        poll_regime=False,
    )
    newer = _sig(
        "rev1", revision=3, sl=96.0, raw={"id": "rev1", "revision": 3, "sl": 96.0, "status": "open"}
    )
    older = _sig(
        "rev1", revision=2, sl=94.0, raw={"id": "rev1", "revision": 2, "sl": 94.0, "status": "open"}
    )
    assert poller.process_signal(newer)
    assert poller.process_signal(older) == []
    assert storage.get_signal_revision(conn, "rev1") == 3
    conn.close()


@respx.mock
def test_http_429_honors_retry_after() -> None:
    route = respx.get(f"{BASE}/ext/signals")
    route.side_effect = [
        httpx.Response(429, json={"detail": "rate_limited"}, headers={"Retry-After": "0"}),
        httpx.Response(200, json={"items": [], "has_more": False}),
    ]
    client = _client()
    page = client.list_signals_page()
    assert page.items == []
    assert route.call_count == 2
    client.close()


@respx.mock
def test_http_429_retry_after_surfaces_when_exhausted() -> None:
    respx.get(f"{BASE}/ext/me").mock(
        return_value=httpx.Response(429, json={"detail": "slow"}, headers={"Retry-After": "0"})
    )
    client = _client()
    with pytest.raises(MtbRateLimitError) as excinfo:
        client.request("GET", "/ext/me", max_retries_on_429=0)
    assert excinfo.value.retry_after == 0.0
    client.close()


@respx.mock
def test_transient_http_500_retries_then_succeeds() -> None:
    route = respx.get(f"{BASE}/ext/me")
    route.side_effect = [
        httpx.Response(503, json={"detail": "unavailable"}),
        httpx.Response(200, json={"ok": True}),
    ]
    client = _client()
    assert client.get_me() == {"ok": True}
    assert route.call_count == 2
    client.close()


@respx.mock
def test_restart_checkpoint_persists_updated_since(tmp_path: Path) -> None:
    payload = {
        "items": [
            {
                "id": "ckpt",
                "symbol": "BTC/USDT",
                "side": "long",
                "entry": 100,
                "sl": 90,
                "tps": [{"price": 110}],
                "status": "open",
                "channel": "live",
                "updated_at": "2026-12-01T10:00:00+00:00",
            }
        ],
        "has_more": False,
        "server_time": "2026-12-01T10:00:00+00:00",
    }
    respx.get(f"{BASE}/ext/signals").mock(return_value=httpx.Response(200, json=payload))
    conn = storage.connect(tmp_path / "ckpt.db")
    cfg = SignalsFilterConfig(max_age_seconds=0, infer_close_when_missing=False)
    client = _client()
    poller = SignalPoller(
        client, conn, cfg, refresh_truncated=False, incremental=True, poll_regime=False
    )
    poller.poll_once()
    watermark = poller.updated_since_watermark
    assert watermark == "2026-12-01T09:58:00+00:00"
    restarted = SignalPoller(
        client, conn, cfg, refresh_truncated=False, incremental=True, poll_regime=False
    )
    assert restarted.updated_since_watermark == watermark
    client.close()
    conn.close()


def test_expiration_and_cancellation_emit_after_open(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "term.db")
    storage.init_schema(conn)
    poller = SignalPoller(
        _FakeMtb(),
        conn,
        SignalsFilterConfig(max_age_seconds=0),
        refresh_truncated=False,
        poll_regime=False,
    )
    poller.process_signal(_sig("term1"))
    expired = poller.process_signal(
        _sig("term1", status="expired", raw={"id": "term1", "status": "expired"})
    )
    cancelled = poller.process_signal(
        _sig("term2", status="cancelled", raw={"id": "term2", "status": "cancelled"})
    )
    assert expired and expired[0].kind == "SignalUpdated"
    assert cancelled and cancelled[0].kind == "SignalCancelled"
    conn.close()


def test_multiple_targets_normalized_from_kucoin_fixture() -> None:
    payload = _recorded()[0]
    sig = normalize_signal(payload.get("raw") or payload)
    assert sig is not None
    assert len(sig.tps) >= 2
    assert sig.market_type == "spot"


def test_moved_stop_is_material_and_followable(tmp_path: Path) -> None:
    mgr, broker, conn = _paper_mgr(tmp_path)
    opened = mgr.handle_signal_opened(_sig("mv1"))
    assert opened.get("ok") is True, opened
    moved = _sig("mv1", sl=97.0, initial_sl=95.0, raw={"id": "mv1", "sl": 97.0, "status": "open"})
    result = mgr.handle_signal_update(moved)
    assert result.get("ok") is True
    stops = [
        o
        for o in storage.list_open_orders(conn)
        if o.get("signal_id") == "mv1" and str(o.get("leg") or "").lower() == "sl"
    ]
    assert stops
    assert float(stops[-1]["price"]) == pytest.approx(97.0)
    conn.close()


def test_partial_exit_reduces_remaining_size(tmp_path: Path) -> None:
    mgr, _broker, conn = _paper_mgr(tmp_path)
    assert mgr.handle_signal_opened(_sig("px1")).get("ok") is True
    pos = storage.get_position(conn, "px1")
    assert pos is not None
    before = float(pos["qty"])
    update = mgr.handle_signal_update(
        _sig(
            "px1",
            status="partial",
            remaining_size=0.5,
            raw={"id": "px1", "status": "partial", "remaining_size": 0.5, "sl": 95.0},
        )
    )
    assert update.get("partial_exit", {}).get("ok") is True
    after = storage.get_position(conn, "px1")
    assert after is not None
    assert float(after["qty"]) < before
    conn.close()


def test_stale_entry_skip_does_not_drop_later_close(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "stale.db")
    storage.init_schema(conn)
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    poller = SignalPoller(
        _FakeMtb(),
        conn,
        SignalsFilterConfig(max_age_seconds=300, follow_api=False),
        refresh_truncated=False,
        poll_regime=False,
    )
    stale = _sig(
        "stale-close",
        created_at=now - timedelta(seconds=400),
        raw={"id": "stale-close", "status": "open", "channel": "live"},
    )
    skipped = poller.process_signal(stale, now=now)
    assert skipped and skipped[0].kind == "SignalSkipped"
    closed = poller.process_signal(
        _sig(
            "stale-close",
            status="closed",
            created_at=now - timedelta(seconds=400),
            raw={"id": "stale-close", "status": "closed"},
        ),
        now=now,
    )
    assert closed and closed[0].kind == "SignalClosed"
    conn.close()


def test_spot_signal_never_mapped_to_perpetual_by_guess(tmp_path: Path) -> None:
    mgr, _broker, conn = _paper_mgr(
        tmp_path, exchange={"name": "kucoin", "market_type": "usdt_swap"}
    )
    payload = _recorded()[0]
    sig = normalize_signal(payload.get("raw") or payload)
    assert sig is not None
    assert sig.market_type == "spot"
    fresh = sig.model_copy(update={"created_at": datetime.now(UTC), "channel": "live"})
    opened = mgr.handle_signal_opened(fresh)
    assert opened == {"ok": False, "reason": "market_type_mismatch"}
    conn.close()


# --- sticky risk skips --------------------------------------------------------


def test_risk_skip_is_persisted_and_reconciler_does_not_retry(tmp_path: Path) -> None:
    mgr, _broker, conn = _paper_mgr(
        tmp_path,
        risk={
            "max_concurrent_positions": 10,
            "max_positions_per_symbol": 5,
            "max_portfolio_risk_pct": 0.01,
        },
        reconciler={"enabled": True, "interval_seconds": 60, "reentry": True},
        recovery={"block_entries_until_reconciled": False},
    )
    sig = _sig("sig_944025fc0e73")
    storage.upsert_processed(
        conn,
        signal_id=sig.id,
        status="open",
        raw_hash=sig.raw_hash(),
        symbol=sig.symbol,
        side=sig.side,
    )
    first = mgr.handle_signal_opened(sig)
    assert first.get("ok") is False
    row = storage.get_processed(conn, sig.id)
    assert row is not None and row.skip_reason
    mtb = _FakeMtb([SignalListPage(items=[sig], raw_items=[], has_more=False)])
    clock = {"t": 0.0}
    rec = LifecycleReconciler(mgr, client=mtb, interval_s=60.0, clock=lambda: clock["t"])
    for _ in range(5):
        clock["t"] += 61.0
        rec.tick()
    retries = conn.execute(
        "SELECT COUNT(*) AS n FROM risk_audit WHERE action = ?", ("reconciler_reentry",)
    ).fetchone()
    assert int(retries["n"]) == 0
    conn.close()


def test_reconsider_flag_defaults_off_and_is_paper_only(tmp_path: Path) -> None:
    cfg = load_config(overrides={"mode": "paper"})
    assert cfg.reconciler.reconsider_risk_skips is False
    live = load_config(overrides={"mode": "live", "reconciler": {"reconsider_risk_skips": True}})
    assert live.reconciler.reconsider_risk_skips is False


def test_paper_reconsider_bounded_and_respects_pause(tmp_path: Path) -> None:
    mgr, broker, conn = _paper_mgr(
        tmp_path,
        risk={
            "max_concurrent_positions": 10,
            "max_positions_per_symbol": 5,
            "max_portfolio_risk_pct": 0.01,
        },
        reconciler={
            "enabled": True,
            "interval_seconds": 60,
            "reentry": True,
            "reconsider_risk_skips": True,
            "reconsider_risk_skips_max_attempts": 2,
        },
    )
    sig = _sig("recon1")
    storage.upsert_processed(
        conn,
        signal_id=sig.id,
        status="open",
        raw_hash=sig.raw_hash(),
        symbol=sig.symbol,
        side=sig.side,
    )
    assert mgr.handle_signal_opened(sig).get("ok") is False
    mgr.pause()
    paused = mgr.handle_signal_opened(sig)
    assert paused.get("ok") is False
    mgr.start()
    # No material state change: still sticky.
    again = mgr.handle_signal_opened(sig)
    assert again.get("ok") is False
    # Material equity change unlocks a bounded paper reconsideration.
    broker.account.balance_usdt = 50_000.0  # type: ignore[attr-defined]
    # Cap still tiny, so risk recheck still rejects, but the attempt is counted.
    retried = mgr.handle_signal_opened(sig)
    assert retried.get("ok") is False
    snap = mgr._risk_reconsider_snapshot(sig.id)
    assert int(snap.get("attempts") or 0) >= 1
    conn.close()


def test_reconsider_never_replays_expired_or_closed(tmp_path: Path) -> None:
    mgr, broker, conn = _paper_mgr(
        tmp_path,
        reconciler={"reconsider_risk_skips": True, "reentry": True},
        risk={
            "max_portfolio_risk_pct": 0.01,
            "max_concurrent_positions": 10,
            "max_positions_per_symbol": 5,
        },
    )
    sig = _sig("dead1")
    storage.upsert_processed(
        conn,
        signal_id=sig.id,
        status="open",
        raw_hash=sig.raw_hash(),
        skip_reason="max_portfolio_risk_pct",
    )
    broker.account.balance_usdt = 80_000.0  # type: ignore[attr-defined]
    closed = _sig("dead1", status="closed", raw={"id": "dead1", "status": "closed"})
    assert mgr._risk_reconsider_allowed(closed) is False
    expired = _sig("dead1", status="expired", raw={"id": "dead1", "status": "expired"})
    assert mgr._risk_reconsider_allowed(expired) is False
    conn.close()


# --- disconnect + SL replacement ---------------------------------------------


def test_post_disconnect_blocks_entries_but_allows_protective_exit(tmp_path: Path) -> None:
    mgr, _broker, conn = _paper_mgr(tmp_path, recovery={"block_entries_until_reconciled": True})
    assert mgr.handle_signal_opened(_sig("hold1")).get("ok") is True
    mgr.mark_unreconciled(reason="disconnect")
    blocked = mgr.handle_signal_opened(_sig("hold2"))
    assert blocked.get("ok") is False and blocked.get("reason") == "awaiting_reconcile"
    closed = mgr.handle_site_close(
        _sig("hold1", status="closed", raw={"id": "hold1", "status": "closed"})
    )
    assert closed.get("ok") is True
    mgr.mark_reconciled()
    conn.close()


class _UnconfirmedStopBroker(PaperBroker):
    def fetch_order(
        self, order_id: str, symbol: str | None = None, *, client_order_id: str | None = None
    ):
        row = super().fetch_order(order_id, symbol, client_order_id=client_order_id)
        if client_order_id and str(client_order_id).endswith("sl1"):
            return None
        return row


def test_sl_replacement_keeps_old_stop_until_exchange_confirms(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "sl.db")
    storage.init_schema(conn)
    cfg = load_config(
        overrides={
            "mode": "paper",
            "data_dir": str(tmp_path / "data"),
            "exchange": {"name": "kucoin", "market_type": "spot"},
            "recovery": {"block_entries_until_reconciled": False},
            "signals": {"max_age_seconds": 0},
        }
    )
    broker = _UnconfirmedStopBroker(starting_balance_usdt=10_000.0)
    broker.connect()
    broker.seed_market("BTC/USDT", min_cost=1.0)
    broker.set_ticker("BTC/USDT", last=100.0)
    mgr = ExecutionManager(cfg, broker, conn)
    mgr.mark_reconciled()
    mgr.start()
    assert mgr.handle_signal_opened(_sig("slkeep")).get("ok") is True
    old = [
        o
        for o in storage.list_open_orders(conn)
        if o.get("signal_id") == "slkeep" and str(o.get("leg") or "").lower() == "sl"
    ]
    assert old
    old_cid = str(old[-1]["client_order_id"])
    moved = mgr.handle_move_stop(_sig("slkeep", sl=97.0, initial_sl=95.0))
    assert moved.get("ok") is False
    assert moved.get("reason") == "sl_verify_failed"
    still = (
        storage.get_order_by_client_id(conn, old_cid)
        if hasattr(storage, "get_order_by_client_id")
        else None
    )
    if still is None:
        still = next(
            (o for o in storage.list_open_orders(conn) if str(o.get("client_order_id")) == old_cid),
            None,
        )
    assert still is not None
    assert str(still.get("status") or "").lower() in {"open", "new", "created"}
    conn.close()


def test_locally_requested_stop_is_not_labeled_exchange_confirmed(tmp_path: Path) -> None:
    mgr, broker, conn = _paper_mgr(tmp_path)
    assert mgr.handle_signal_opened(_sig("lab1")).get("ok") is True
    # Force the venue lookup to miss: local remember_order must not count as confirmed.
    broker.fetch_order = lambda *a, **k: None  # type: ignore[method-assign]
    assert mgr._stop_exchange_confirmed("missing-cid", symbol="BTC/USDT") is False
    conn.close()
