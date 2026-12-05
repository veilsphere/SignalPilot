"""Fail-closed safe risk defaults, migration clamp, follow_api binding."""

from __future__ import annotations

from pathlib import Path

import yaml

from signalpilot.config import load_config
from signalpilot.risk.safe_defaults import (
    SAFE_MAX_CONCURRENT_POSITIONS,
    SAFE_RISK_PCT,
    apply_safe_risk_defaults,
    describe_risk_guards_active,
)
from signalpilot.signals.filters import apply_filters
from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel


def _sig(strategy_id: str = "154") -> NormalizedSignal:
    return NormalizedSignal(
        id="s1",
        strategy_id=strategy_id,
        strategy_name="k5",
        symbol="CRV/USDT",
        side="long",
        entry=1.0,
        sl=0.94,
        initial_sl=0.94,
        account_risk_pct=2.0,
        tps=[TakeProfitLevel(price=1.05)],
        status="open",
        raw={"id": "s1", "strategy_id": strategy_id},
    )


def test_empty_config_gets_safe_defaults() -> None:
    cfg = load_config()
    assert "154" in cfg.signals.strategy_deny
    assert cfg.risk.max_concurrent_positions == 5
    assert cfg.risk.max_positions_per_strategy == 2
    assert cfg.risk.max_entries_per_hour == 2
    assert cfg.risk.max_correlated_alts == 2
    assert cfg.sizing.risk_pct == SAFE_RISK_PCT
    assert cfg.risk.max_stop_distance_pct == 6.0
    assert cfg.risk.daily_loss_limit_pct == 3.0
    assert cfg.risk.max_drawdown_pct == 10.0
    assert cfg.risk.losing_streak_limit == 3
    assert cfg.risk.losing_streak_pause_hours == 12.0
    assert cfg.risk.allow_unsafe_override is False
    banner = describe_risk_guards_active(cfg)
    assert "Risk guards ACTIVE" in banner
    assert "max_concurrent_positions=5" in banner


def test_old_dangerous_config_is_clamped_with_backup(tmp_path: Path) -> None:
    path = tmp_path / "old.yaml"
    dangerous = {
        "mode": "paper",
        "sizing": {"mode": "risk_pct", "risk_pct": 2.0},
        "risk": {
            "max_concurrent_positions": 10,
            "daily_loss_limit_pct": 5.0,
            "max_drawdown_pct": 20.0,
            "losing_streak_pause_hours": 1.0,
        },
        "signals": {
            "strategy_deny": [],
            "follow_api": True,
        },
        "safety": {"stop_distance_max_pct": 15.0},
    }
    path.write_text(yaml.safe_dump(dangerous), encoding="utf-8")
    cfg = load_config(path, persist_migration=True)
    assert cfg.risk.max_concurrent_positions == SAFE_MAX_CONCURRENT_POSITIONS
    assert cfg.sizing.risk_pct == SAFE_RISK_PCT
    assert cfg.risk.daily_loss_limit_pct == 3.0
    assert cfg.risk.max_drawdown_pct == 10.0
    assert cfg.risk.losing_streak_pause_hours == 12.0
    assert "154" in cfg.signals.strategy_deny
    assert cfg.safety.stop_distance_max_pct == 6.0
    backups = list(tmp_path.glob("old.yaml.bak.*"))
    assert len(backups) == 1
    restored = yaml.safe_load(backups[0].read_text(encoding="utf-8"))
    assert restored["risk"]["max_concurrent_positions"] == 10
    rewritten = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert rewritten["risk"]["max_concurrent_positions"] == 5


def test_follow_api_cannot_bypass_strategy_or_portfolio_guards() -> None:
    cfg = load_config(
        overrides={
            "signals": {
                "follow_api": True,
                "strategy_deny": ["154"],
                "strategy_ids": [],
            },
            "risk": {"max_concurrent_positions": 5},
        }
    )
    denied = apply_filters(_sig("154"), cfg.signals)
    assert denied.accepted is False
    assert denied.reason == "strategy_denied"
    # Empty allowlist + follow_api still denies 154 via default deny list.
    assert "154" in cfg.signals.strategy_deny


def test_allow_unsafe_override_keeps_loose_values(tmp_path: Path) -> None:
    path = tmp_path / "unsafe.yaml"
    raw = {
        "mode": "paper",
        "sizing": {"mode": "risk_pct", "risk_pct": 2.0},
        "risk": {
            "allow_unsafe_override": True,
            "max_concurrent_positions": 10,
        },
        "signals": {"strategy_deny": []},
    }
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    cfg = load_config(path, persist_migration=True)
    assert cfg.risk.allow_unsafe_override is True
    assert cfg.risk.max_concurrent_positions == 10
    assert cfg.sizing.risk_pct == 2.0
    # Deny list left empty only when override is on.
    assert "154" not in cfg.signals.strategy_deny


def test_stricter_values_are_preserved() -> None:
    cfg = load_config(
        overrides={
            "risk": {
                "max_concurrent_positions": 2,
                "daily_loss_limit_pct": 1.0,
                "losing_streak_pause_hours": 24.0,
            },
            "sizing": {"mode": "risk_pct", "risk_pct": 0.5},
        }
    )
    assert cfg.risk.max_concurrent_positions == 2
    assert cfg.risk.daily_loss_limit_pct == 1.0
    assert cfg.risk.losing_streak_pause_hours == 24.0
    assert cfg.sizing.risk_pct == 0.5


def test_apply_safe_defaults_in_memory_without_path() -> None:
    out, changes = apply_safe_risk_defaults(
        {"risk": {"max_concurrent_positions": 10}},
        path=None,
        write=False,
    )
    assert out["risk"]["max_concurrent_positions"] == 5
    assert any("max_concurrent_positions" in c for c in changes)


def test_restart_readopts_open_position_and_protective_orders(tmp_path: Path) -> None:
    """Update/restart must re-adopt open positions + existing SL/TP — never flatten."""
    from signalpilot.exchange.paper import PaperBroker
    from signalpilot.execution.manager import ExecutionManager
    from signalpilot.execution.recovery import reconcile_on_startup
    from signalpilot.storage import db as storage

    cfg = load_config(
        overrides={
            "mode": "paper",
            "entry": {"type": "market", "max_slippage_pct": 1.0},
            "recovery": {"fallback_sl_pct": 5.0},
        }
    )
    db_path = tmp_path / "readopt.db"
    conn = storage.connect(db_path)
    storage.init_schema(conn)
    broker = PaperBroker()
    broker.connect()
    broker.seed_market("BTC/USDT", min_cost=1.0)
    broker.set_ticker("BTC/USDT", last=100.0, bid=99.9, ask=100.1)
    mgr = ExecutionManager(cfg, broker, conn)
    mgr.mark_reconciled()
    mgr.start()
    opened = mgr.handle_signal_opened(
        NormalizedSignal(
            id="readopt1",
            strategy_id="157",
            strategy_name="s",
            symbol="BTC/USDT",
            side="long",
            entry=100.0,
            sl=95.0,
            initial_sl=95.0,
            account_risk_pct=1.0,
            tps=[TakeProfitLevel(price=110.0)],
            status="open",
            raw={"id": "readopt1", "strategy_id": "157"},
        )
    )
    assert opened.get("ok") is True
    open_before = storage.list_open_positions(conn)
    orders_before = storage.list_open_orders(conn)
    assert len(open_before) >= 1
    protective_before = [
        o for o in orders_before if str(o.get("leg") or "") in {"sl", "tp", "stop"}
    ]
    conn.close()

    conn2 = storage.connect(db_path)
    storage.init_schema(conn2)
    broker2 = PaperBroker()
    broker2.connect()
    broker2.seed_market("BTC/USDT", min_cost=1.0)
    broker2.set_ticker("BTC/USDT", last=100.0, bid=99.9, ask=100.1)
    if "BTC/USDT" in broker.account.positions:
        broker2.account.positions["BTC/USDT"] = dict(broker.account.positions["BTC/USDT"])
    for order in broker.account.orders.values():
        broker2.account.orders[order["id"]] = dict(order)
    report = reconcile_on_startup(conn2, broker2, cfg)
    open_after = storage.list_open_positions(conn2)
    orders_after = storage.list_open_orders(conn2)
    assert len(open_after) >= 1
    assert {p["signal_id"] for p in open_after} >= {p["signal_id"] for p in open_before}
    # Restart reconcile must not invent a flatten / wipe protective book.
    assert report.alerts is not None
    assert not any("flatten" in a.lower() for a in report.alerts)
    if protective_before:
        protective_after = [
            o for o in orders_after if str(o.get("leg") or "") in {"sl", "tp", "stop"}
        ]
        assert protective_after or report.repaired_stops
    conn2.close()
