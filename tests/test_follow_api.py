"""Opt-in follow-the-API execution mode."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from signalpilot.config import Mode, SignalsFilterConfig, default_config, load_config
from signalpilot.emergency.engine import EmergencyEngine, EmergencyLevel
from signalpilot.exchange.paper import PaperBroker
from signalpilot.exchange.shadow import ShadowExchangeWrapper
from signalpilot.execution.manager import ExecutionManager
from signalpilot.regime.consumer import MarketRegimeConsumer
from signalpilot.risk.limits import KillReason, OpenPosition, RiskGuard
from signalpilot.signals.filters import apply_filters
from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel, normalize_signal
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
        "account_risk_pct": 0.2,
        "tps": [TakeProfitLevel(price=105.0)],
        "status": "open",
        "created_at": datetime.now(UTC),
        "raw": {"id": "s-live", "source": "library_signal_active"},
    }
    base.update(kwargs)
    return NormalizedSignal(**base)


def _paper_mgr(tmp_path: Path, *, follow_api: bool, **overrides: object) -> tuple[ExecutionManager, PaperBroker]:
    payload = {
        "mode": "paper",
        "signals": {"follow_api": follow_api, "max_age_seconds": 300},
        "recovery": {"block_entries_until_reconciled": True},
        "risk": {"max_concurrent_positions": 1, "max_positions_per_symbol": 1, "max_portfolio_risk_pct": 0.01},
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
    assert apply_filters(denied, cfg, now=now, operator_mode=Mode.live).reason == "strategy_not_allowed"


def test_follow_api_on_bypasses_age_and_local_metadata_filters() -> None:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    cfg = SignalsFilterConfig(
        follow_api=True,
        max_age_seconds=300,
        strategy_allow=["keep"],
        min_score=0.99,
        require_sl=True,
        require_at_least_one_tp=True,
    )
    stale = _sig(
        created_at=now - timedelta(seconds=400),
        strategy_id="other",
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


def test_follow_api_on_executes_signal_blocked_by_regime_reconcile_caps(
    tmp_path: Path,
) -> None:
    mgr, _broker = _paper_mgr(tmp_path, follow_api=True)
    mgr.start()  # not marked reconciled
    mgr.regime.ingest(
        {"state": "CRISIS", "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat()}
    )
    mgr.emergency.trigger(EmergencyLevel.level_1, reason="unprotected_position", detail="auto")
    # Occupied book / caps would also block when follow_api is off.
    mgr.sizer.book.add(
        OpenPosition(
            signal_id="already",
            strategy_id=None,
            initial_qty=1.0,
            remaining_qty=1.0,
            initial_risk_usdt=500.0,
        )
    )
    result = mgr.handle_signal_opened(_sig())
    assert result["ok"] is True, result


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
        if o.get("signal_id") == "s-live" and str(o.get("status") or "").lower() in {"open", "new", "submitted"}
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
