"""Opt-in follow-the-API execution mode."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from signalpilot.config import Mode, SignalsFilterConfig, default_config, load_config
from signalpilot.emergency.engine import EmergencyLevel
from signalpilot.exchange.paper import PaperBroker
from signalpilot.exchange.shadow import ShadowExchangeWrapper
from signalpilot.execution.manager import ExecutionManager
from signalpilot.risk.limits import KillReason, OpenPosition
from signalpilot.signals.filters import apply_filters
from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel, normalize_signal
from signalpilot.signals.poller import SignalPoller
from signalpilot.signals.webhook import parse_webhook_body
from signalpilot.storage import db as storage


def _sig(**kwargs: object) -> NormalizedSignal:
    base: dict[str, object] = {
        "id": "s-live",
        "symbol": "BTCUSDT",
        "side": "long",
        "entry": 100.0,
        "sl": 95.0,
        "initial_sl": 95.0,
        "account_risk_pct": 0.5,
        "tps": [TakeProfitLevel(price=105.0)],
        "status": "open",
        "created_at": datetime.now(UTC),
        "raw": {"id": "s-live", "source": "library_signal_active"},
    }
    base.update(kwargs)
    return NormalizedSignal(**base)


def _paper_mgr(
    tmp_path: Path, *, follow_api: bool, **overrides: object
) -> tuple[ExecutionManager, PaperBroker]:
    payload = {
        "mode": "paper",
        "signals": {"follow_api": follow_api, "max_age_seconds": 300},
        "recovery": {"block_entries_until_reconciled": True},
        "risk": {
            "max_concurrent_positions": 10,
            "max_positions_per_symbol": 1,
            "max_portfolio_risk_pct": 2.0,
        },
        "entry": {"type": "market", "max_slippage_pct": 1.0},
    }
    payload.update(overrides)
    cfg = load_config(overrides=payload)
    conn = storage.connect(tmp_path / "follow.db")
    storage.init_schema(conn)
    broker = PaperBroker(starting_balance_usdt=10_000.0, max_slippage_pct=1.0)
    broker.connect()
    broker.seed_market("BTC/USDT", amount_step=0.0001, min_cost=1.0)
    broker.set_ticker("BTC/USDT", last=100.0, bid=99.95, ask=100.05)
    mgr = ExecutionManager(cfg, broker, conn)
    return mgr, broker


def test_default_follow_api_is_off() -> None:
    assert default_config().signals.follow_api is False
    example = Path(__file__).resolve().parents[1] / "configs" / "example.yaml"
    assert load_config(example).signals.follow_api is False


def test_default_off_preserves_age_and_allowlist_skips() -> None:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    cfg = SignalsFilterConfig(follow_api=False, max_age_seconds=300, strategy_allow=["keep"])
    stale = _sig(created_at=now - timedelta(seconds=400), strategy_id="keep")
    denied = _sig(created_at=now, strategy_id="other")
    assert apply_filters(stale, cfg, now=now, operator_mode=Mode.live).reason == "too_old"
    assert (
        apply_filters(denied, cfg, now=now, operator_mode=Mode.live).reason
        == "strategy_not_allowed"
    )


def test_follow_api_on_bypasses_age_and_local_metadata_filters() -> None:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    cfg = SignalsFilterConfig(
        follow_api=True,
        max_age_seconds=300,
        strategy_allow=["keep"],
        strategy_deny=[],
        min_score=0.99,
        require_sl=True,
        require_at_least_one_tp=True,
    )
    # Strategy allowlist stays binding under follow_api.
    denied = _sig(
        created_at=now - timedelta(seconds=400),
        strategy_id="other",
        score=0.1,
        sl=None,
        tps=[],
    )
    assert (
        apply_filters(denied, cfg, now=now, operator_mode=Mode.live).reason
        == "strategy_not_allowed"
    )
    # Soft metadata (age / score / missing SL-TP) is still bypassed when strategy is allowed.
    stale = _sig(
        created_at=now - timedelta(seconds=400),
        strategy_id="keep",
        score=0.1,
        sl=None,
        tps=[],
    )
    assert apply_filters(stale, cfg, now=now, operator_mode=Mode.live).accepted is True


def test_follow_api_still_drops_paper_and_inactive() -> None:
    cfg = SignalsFilterConfig(follow_api=True, drop_paper_or_inactive=False)
    paper = _sig(channel="paper", raw={"id": "s-live", "channel": "paper"})
    inactive = _sig(raw={"id": "s-live", "source": "library_signal_inactive"})
    assert apply_filters(paper, cfg, operator_mode=Mode.live).reason == "site_paper"
    assert apply_filters(inactive, cfg, operator_mode=Mode.live).reason == "signal_inactive"
    # Paper operator may still take paper-channel rows.
    assert apply_filters(paper, cfg, operator_mode=Mode.paper).accepted is True


def test_follow_api_on_executes_signal_blocked_by_regime_and_reconcile(
    tmp_path: Path,
) -> None:
    mgr, _broker = _paper_mgr(tmp_path, follow_api=True)
    mgr.start()  # not marked reconciled
    mgr.regime.ingest(
        {"state": "CRISIS", "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat()}
    )
    mgr.emergency.trigger(EmergencyLevel.level_1, reason="unprotected_position", detail="auto")
    result = mgr.handle_signal_opened(_sig())
    assert result["ok"] is True, result


def test_follow_api_capital_caps_and_kills_still_bind(tmp_path: Path) -> None:
    tight, _ = _paper_mgr(
        tmp_path / "caps",
        follow_api=True,
        risk={
            "max_concurrent_positions": 1,
            "max_positions_per_symbol": 1,
            "max_portfolio_risk_pct": 0.01,
        },
    )
    tight.mark_reconciled()
    tight.start()
    tight.sizer.book.add(
        OpenPosition(
            signal_id="already",
            strategy_id=None,
            initial_qty=1.0,
            remaining_qty=1.0,
            initial_risk_usdt=500.0,
        )
    )
    blocked = tight.handle_signal_opened(_sig(id="new-live"))
    assert blocked["ok"] is False
    assert blocked["reason"] in {"max_concurrent_positions", "max_portfolio_risk_pct"}

    killed, _ = _paper_mgr(tmp_path / "dd", follow_api=True)
    killed.mark_reconciled()
    killed.start()
    killed.risk_guard.kill(KillReason.max_drawdown)
    dd = killed.handle_signal_opened(_sig(id="dd-live"))
    assert dd["ok"] is False
    assert str(dd["reason"]).startswith("killed:")


def test_follow_api_off_still_skips_regime_reconcile_and_caps(tmp_path: Path) -> None:
    mgr, _broker = _paper_mgr(tmp_path / "off", follow_api=False)
    mgr.start()
    blocked = mgr.handle_signal_opened(_sig(id="a"))
    assert blocked["ok"] is False and blocked["reason"] == "awaiting_reconcile"
    mgr.mark_reconciled()
    mgr.regime.ingest(
        {"state": "CRISIS", "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat()}
    )
    blocked = mgr.handle_signal_opened(_sig(id="b"))
    assert blocked["ok"] is False and blocked["reason"] == "regime_block"


def test_follow_api_operator_kill_and_operator_emergency_still_block(tmp_path: Path) -> None:
    mgr, _broker = _paper_mgr(tmp_path / "kill", follow_api=True)
    mgr.mark_reconciled()
    mgr.start()
    mgr.risk_guard.kill(KillReason.manual)
    killed = mgr.handle_signal_opened(_sig(id="k1"))
    assert killed["ok"] is False
    assert str(killed["reason"]).startswith("killed:")

    mgr2, _ = _paper_mgr(tmp_path / "emerg", follow_api=True)
    mgr2.mark_reconciled()
    mgr2.start()
    mgr2.emergency.trigger(EmergencyLevel.level_1, reason="operator_pause_l1", detail="dash")
    paused = mgr2.handle_signal_opened(_sig(id="k2"))
    assert paused["ok"] is False and paused["reason"] == "emergency_block"


def test_follow_api_close_and_manual_close_flatten_promptly(tmp_path: Path) -> None:
    mgr, broker = _paper_mgr(tmp_path / "close", follow_api=True)
    mgr.mark_reconciled()
    mgr.start()
    opened = mgr.handle_signal_opened(_sig())
    assert opened["ok"] is True
    assert storage.list_open_positions(mgr.conn)
    assert storage.list_open_orders(mgr.conn)

    closed = normalize_signal(
        {"id": "s-live", "symbol": "BTCUSDT", "side": "long", "status": "manually_closed"}
    )
    assert closed is not None and closed.status == "closed"
    result = mgr.handle_site_close(closed)
    assert result["ok"] is True
    pos = storage.get_position(mgr.conn, "s-live")
    assert pos is None or float(pos.get("qty") or 0) == 0.0 or pos.get("status") == "closed"
    # Outstanding entry/SL/TP legs were cancelled or flattened; no invented PnL key.
    assert "pnl" not in result
    open_legs = [
        o
        for o in storage.list_open_orders(mgr.conn)
        if o.get("signal_id") == "s-live"
        and str(o.get("status") or "").lower() in {"open", "new", "submitted"}
    ]
    assert open_legs == []


def test_webhook_manual_close_is_a_close_event() -> None:
    events = parse_webhook_body(
        b'{"event":"signal.manual_close","data":{"id":"s9","symbol":"ETHUSDT","status":"manually_closed"}}'
    )
    assert events
    assert events[0].kind == "SignalClosed"
    assert events[0].signal.status == "closed"


def test_follow_api_paper_and_shadow_cannot_place_real_orders(tmp_path: Path) -> None:
    cfg = load_config(overrides={"mode": "paper", "signals": {"follow_api": True}})
    conn = storage.connect(tmp_path / "paper.db")
    storage.init_schema(conn)
    paper = PaperBroker(starting_balance_usdt=10_000.0)
    paper.connect()
    paper.seed_market("BTC/USDT", min_cost=1.0)
    paper.set_ticker("BTC/USDT", last=100.0)
    mgr = ExecutionManager(cfg, paper, conn)
    mgr.mark_reconciled()
    mgr.start()
    assert mgr.handle_signal_opened(_sig()).get("ok") is True
    # Paper venue name is recorded; this is not a live exchange adapter.
    assert paper.__class__.__name__ == "PaperBroker"

    inner = PaperBroker(starting_balance_usdt=10_000.0)
    inner.connect()
    inner.seed_market("BTC/USDT", min_cost=1.0)
    inner.set_ticker("BTC/USDT", last=100.0)
    before_orders = dict(inner.account.orders)
    shadow = ShadowExchangeWrapper(inner)
    shadow_cfg = load_config(overrides={"mode": "shadow", "signals": {"follow_api": True}})
    conn2 = storage.connect(tmp_path / "shadow.db")
    storage.init_schema(conn2)
    smgr = ExecutionManager(shadow_cfg, shadow, conn2)
    smgr.mark_reconciled()
    smgr.start()
    result = smgr.handle_signal_opened(_sig(id="shadow-1"))
    assert result["ok"] is False
    # The live/testnet inner adapter must not receive create or cancel.
    assert inner.account.orders == before_orders


def test_follow_api_rechecks_sticky_too_old_skip(tmp_path: Path) -> None:
    """A live-channel too_old skip must be retried after follow_api is turned on."""
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    stale_at = now - timedelta(seconds=400)
    signal = _sig(
        id="stale-live",
        created_at=stale_at,
        raw={"id": "stale-live", "source": "library_signal_active"},
    )
    conn = storage.connect(tmp_path / "skip.db")
    storage.init_schema(conn)

    class _NoClient:
        def close(self) -> None:
            return None

    off_cfg = SignalsFilterConfig(follow_api=False, max_age_seconds=300)
    poller = SignalPoller(_NoClient(), conn, off_cfg, refresh_truncated=False, poll_regime=False)
    first = poller.process_signal(signal, now=now)
    assert first and first[0].kind == "SignalSkipped"
    assert first[0].reason == "too_old"

    # Same payload, still off: sticky skip, no new event.
    second = poller.process_signal(signal, now=now)
    assert second == []

    on_cfg = SignalsFilterConfig(follow_api=True, max_age_seconds=300)
    poller_on = SignalPoller(_NoClient(), conn, on_cfg, refresh_truncated=False, poll_regime=False)
    retried = poller_on.process_signal(signal, now=now)
    assert retried and retried[0].kind == "SignalOpened"
    row = storage.get_processed(conn, "stale-live")
    assert row is not None
    assert row.skip_reason is None
    conn.close()


def test_follow_api_keeps_denylist_sticky(tmp_path: Path) -> None:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    signal = _sig(id="banned", symbol="ETHUSDT", created_at=now)
    conn = storage.connect(tmp_path / "deny.db")
    storage.init_schema(conn)

    class _NoClient:
        def close(self) -> None:
            return None

    cfg = SignalsFilterConfig(follow_api=True, symbol_deny=["ETH/USDT"])
    poller = SignalPoller(_NoClient(), conn, cfg, refresh_truncated=False, poll_regime=False)
    first = poller.process_signal(signal, now=now)
    assert first and first[0].kind == "SignalSkipped"
    assert first[0].reason == "symbol_denied"
    second = poller.process_signal(signal, now=now)
    assert second == []
    conn.close()


def test_follow_api_unknown_order_does_not_freeze_other_signals(tmp_path: Path) -> None:
    """A failed/unknown order must not pause the rest of the book when follow_api is on."""
    mgr, _broker = _paper_mgr(tmp_path / "unk", follow_api=True)
    mgr.mark_reconciled()
    mgr.start()
    storage.upsert_order(
        mgr.conn,
        client_order_id="mtb38a42bcfentry0",
        exchange_order_id=None,
        signal_id="38a42bcf",
        leg="entry",
        symbol="ETHFI/USDT",
        side="buy",
        status="unknown",
        qty=19.214315,
        filled=0.0,
        price=1.0,
    )
    same = mgr.handle_signal_opened(_sig(id="38a42bcf", symbol="ETHFIUSDT"))
    assert same["ok"] is False
    assert same["reason"] == "unknown_order_block"
    other = mgr.handle_signal_opened(_sig(id="other-live", symbol="BTCUSDT"))
    assert other["ok"] is True, other


def test_follow_api_off_unknown_order_still_freezes_others(tmp_path: Path) -> None:
    mgr, _broker = _paper_mgr(tmp_path / "unk-off", follow_api=False)
    mgr.mark_reconciled()
    mgr.start()
    storage.upsert_order(
        mgr.conn,
        client_order_id="mtb38a42bcfentry0",
        exchange_order_id=None,
        signal_id="38a42bcf",
        leg="entry",
        symbol="ETHFI/USDT",
        side="buy",
        status="unknown",
        qty=19.214315,
        filled=0.0,
        price=1.0,
    )
    other = mgr.handle_signal_opened(_sig(id="other-live", symbol="BTCUSDT"))
    assert other["ok"] is False
    assert other["reason"] == "unknown_orders_pending_reconcile"


def test_kucoin_business_errors_are_definite_rejects() -> None:
    from signalpilot.execution.venue_reject import is_definite_venue_reject

    assert is_definite_venue_reject("KuCoin API 400100: Order size increment invalid")
    assert is_definite_venue_reject("KuCoin API 200004: Balance insufficient!")
    assert not is_definite_venue_reject("KuCoin API 200000: OK")
    assert not is_definite_venue_reject("timeout connecting to venue")


def test_follow_api_requires_price_near_entry_even_before_five_minutes(tmp_path: Path) -> None:
    mgr, broker = _paper_mgr(
        tmp_path / "near", follow_api=True, entry={"type": "market", "max_slippage_pct": 0.15}
    )
    broker.max_slippage_pct = 0.15
    mgr.mark_reconciled()
    mgr.start()
    now = datetime.now(UTC)
    far = _sig(
        id="far-live",
        created_at=now,
        entry=100.0,
        tps=[TakeProfitLevel(price=150.0)],
    )
    broker.set_ticker("BTC/USDT", last=110.0, bid=109.9, ask=110.1)
    result = mgr.handle_signal_opened(far)
    assert result["ok"] is False
    assert result["reason"] == "price_not_near_entry"


def test_follow_api_prefers_entry_zone_over_slippage(tmp_path: Path) -> None:
    from signalpilot.signals.models import EntryZone

    mgr, broker = _paper_mgr(tmp_path / "zone", follow_api=True)
    mgr.mark_reconciled()
    mgr.start()
    now = datetime.now(UTC)
    # Entry sits inside the zone; last=100 is within a wide slippage band of
    # entry but still outside the zone, so the zone must win.
    sig = _sig(id="zone-live", created_at=now, entry=93.0, sl=88.0, initial_sl=88.0)
    sig.entry_zone = EntryZone(low=90.0, high=95.0)
    broker.set_ticker("BTC/USDT", last=100.0, bid=99.95, ask=100.05)
    result = mgr.handle_signal_opened(sig)
    assert result["ok"] is False
    assert result["reason"] == "price_outside_entry_zone"

    broker.set_ticker("BTC/USDT", last=93.0, bid=92.95, ask=93.05)
    retry = mgr.handle_signal_opened(sig)
    assert retry["ok"] is True, retry


def test_follow_api_after_five_minutes_enters_only_if_still_near(tmp_path: Path) -> None:
    mgr, broker = _paper_mgr(
        tmp_path / "age", follow_api=True, entry={"type": "market", "max_slippage_pct": 0.15}
    )
    broker.max_slippage_pct = 0.15
    mgr.mark_reconciled()
    mgr.start()
    now = datetime.now(UTC)
    stale = now - timedelta(seconds=400)
    far = _sig(
        id="stale-far",
        created_at=stale,
        entry=100.0,
        tps=[TakeProfitLevel(price=150.0)],
    )
    broker.set_ticker("BTC/USDT", last=110.0, bid=109.9, ask=110.1)
    skipped = mgr.handle_signal_opened(far)
    assert skipped["ok"] is False
    assert skipped["reason"] == "price_not_near_entry_after_max_age"

    near = _sig(id="stale-near", created_at=stale, entry=100.0)
    broker.set_ticker("BTC/USDT", last=100.05, bid=100.0, ask=100.1)
    entered = mgr.handle_signal_opened(near)
    assert entered["ok"] is True, entered


def test_follow_api_counts_unfilled_entry_orders_toward_caps(tmp_path: Path) -> None:
    mgr, _broker = _paper_mgr(
        tmp_path / "unfilled",
        follow_api=True,
        risk={
            "max_concurrent_positions": 1,
            "max_positions_per_symbol": 1,
            "max_portfolio_risk_pct": 2.0,
        },
    )
    mgr.mark_reconciled()
    mgr.start()
    storage.upsert_order(
        mgr.conn,
        client_order_id="mtbpendingentry0",
        exchange_order_id="ex-1",
        signal_id="pending-live",
        leg="entry",
        symbol="ETH/USDT",
        side="buy",
        status="open",
        qty=1.0,
        filled=0.0,
        price=100.0,
    )
    blocked = mgr.handle_signal_opened(_sig(id="other-live"))
    assert blocked["ok"] is False
    assert blocked["reason"] == "max_concurrent_positions"


def test_follow_api_refuses_when_free_margin_is_insufficient(tmp_path: Path) -> None:
    mgr, broker = _paper_mgr(tmp_path / "margin", follow_api=True)
    broker.set_available_quote(0.01)
    mgr.mark_reconciled()
    mgr.start()
    result = mgr.handle_signal_opened(_sig(id="margin-live"))
    assert result["ok"] is False
    assert result["reason"] == "insufficient_free_margin"


def test_follow_api_clamps_api_risk_to_sizing_risk_pct() -> None:
    from signalpilot.config import SizingConfig
    from signalpilot.risk.settings import load_risk_settings
    from signalpilot.risk.sizing import resolve_account_risk_pct

    settings = load_risk_settings(default_risk_pct=1.0, max_risk_pct=2.0)
    cfg = SizingConfig(risk_pct=0.5)
    choice = resolve_account_risk_pct(
        _sig(account_risk_pct=0.75), settings, follow_api=True, sizing=cfg
    )
    assert choice.pct == 0.5 and choice.clamped is True
    tighter = resolve_account_risk_pct(
        _sig(account_risk_pct=0.3), settings, follow_api=True, sizing=cfg
    )
    assert tighter.pct == 0.3 and tighter.clamped is False


def test_follow_api_clamps_api_risk_to_portfolio_cap(tmp_path: Path) -> None:
    from signalpilot.config import SizingConfig
    from signalpilot.risk.settings import load_risk_settings
    from signalpilot.risk.sizing import PositionSizer

    settings = load_risk_settings(
        max_total_open_risk_pct=2.0, default_risk_pct=0.5, max_risk_pct=10.0
    )
    sizer = PositionSizer(
        config=SizingConfig(risk_pct=10.0),
        settings=settings,
        leverage=1,
    )
    # 5% API risk on 10k with a 5% stop is too large vs a 2% portfolio cap.
    # Default policy is strict reject; REDUCE_TO_FIT is a separate paper opt-in.
    big = _sig(id="clamp-live", account_risk_pct=5.0, entry=100.0, sl=95.0, initial_sl=95.0)
    result = sizer.plan_entry(big, equity=10_000.0, follow_api=True, max_portfolio_risk_pct=2.0)
    assert result.ok is False, result
    assert result.reject_reason in {"max_portfolio_risk_pct", "max_total_open_risk"}
    fitted = sizer.plan_entry(
        big,
        equity=10_000.0,
        follow_api=True,
        max_portfolio_risk_pct=2.0,
        reduce_to_fit=True,
        mode="paper",
    )
    assert fitted.ok is True, fitted
    assert fitted.risk_clamped is True
    assert fitted.risk_usdt is not None
    assert fitted.risk_usdt / 10_000.0 * 100.0 <= 2.0 + 1e-6
