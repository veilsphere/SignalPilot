"""Operator glance metrics for sticky bar and overview (no secrets)."""

from __future__ import annotations

import sqlite3
from typing import Any

from signalpilot.config import AppConfig, Mode
from signalpilot.emergency.engine import EmergencyEngine
from signalpilot.execution.guardian import audit_protection
from signalpilot.execution.unknown_guard import count_unresolved_unknown
from signalpilot.gui.botctl import BotStatus
from signalpilot.gui.live_arm import is_live_armed
from signalpilot.operator_audit import record_entry_gate_if_changed
from signalpilot.regime.consumer import MarketRegimeConsumer
from signalpilot.storage import db as storage

_FILTERED_REASONS = frozenset(
    {"paper_or_inactive", "site_paper", "signal_inactive"}
)


def _reconcile_state(conn: sqlite3.Connection, *, cfg: AppConfig, bot_running: bool) -> str:
    if not bot_running:
        return "unavailable"
    if not cfg.recovery.block_entries_until_reconciled:
        return "ok"
    row = conn.execute(
        "SELECT created_at FROM risk_audit WHERE action LIKE '%reconcile%' "
        "ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return "ok" if row else "pending"


def _recent_filter_block(conn: sqlite3.Connection) -> str | None:
    """If recent signals were only skipped as paper/inactive, return that reason."""
    rows = conn.execute(
        "SELECT skip_reason FROM processed_signals "
        "ORDER BY last_seen_at DESC LIMIT 20"
    ).fetchall()
    skips = [str(r[0]) for r in rows if r[0]]
    if not skips:
        return None
    filtered = [r for r in skips if r in _FILTERED_REASONS]
    if filtered and len(filtered) == len(skips):
        # Prefer a specific reason when they all match one code.
        uniq = set(filtered)
        if len(uniq) == 1:
            return next(iter(uniq))
        return "paper_or_inactive"
    return None


def entry_gate_status(
    conn: sqlite3.Connection,
    *,
    cfg: AppConfig,
    bot: BotStatus,
    killed: bool,
) -> tuple[bool, str]:
    """Return (open, machine reason) for new entries — operator-visible gates only.

    Does not treat a missing reconcile audit row as a closed gate: the running
    worker reconciles in memory at startup, and a missing log must not flip the
    dashboard to 'disabled' while the process is already accepting entries.
    """
    from signalpilot.execution.follow_api import (
        follow_api_enabled,
        is_binding_emergency_reason,
        is_operator_kill_reason,
    )

    emerg_engine = EmergencyEngine(conn)
    level = int(emerg_engine.level)
    follow = follow_api_enabled(cfg)
    if killed:
        reason = storage.load_risk_state(conn).reason
        if not follow or is_operator_kill_reason(reason) or not reason:
            return False, "killed"
    if not emerg_engine.allows_new_entries():
        if not follow or is_binding_emergency_reason(emerg_engine.reason):
            from signalpilot.execution.entry_halt import halt_reason_for_gate

            return False, halt_reason_for_gate(emerg_engine)
    if not bot.running:
        return False, "worker_stopped"
    regime = MarketRegimeConsumer(conn)
    if not follow and not regime.allows_new_entries():
        return False, "regime_block"
    return True, "open"


def operator_glance(
    conn: sqlite3.Connection,
    *,
    cfg: AppConfig,
    bot: BotStatus,
    killed: bool,
) -> dict[str, Any]:
    emerg_engine = EmergencyEngine(conn)
    emerg = storage.load_emergency(conn)
    guardian = audit_protection(conn)
    open_positions = storage.list_open_positions(conn)
    protected = sum(1 for p in open_positions if p.get("has_stop"))
    unresolved_unknown = count_unresolved_unknown(conn)
    critical = len(guardian.unprotected) + unresolved_unknown + (1 if killed else 0)

    entry_open, entry_reason = entry_gate_status(conn, cfg=cfg, bot=bot, killed=killed)
    try:
        record_entry_gate_if_changed(
            conn, open=entry_open, reason=entry_reason, actor="system", source="dashboard"
        )
    except Exception:
        # Glance must never fail the page if audit write has a problem.
        pass

    reconcile_state = _reconcile_state(conn, cfg=cfg, bot_running=bool(bot.running))
    filter_block = _recent_filter_block(conn) if entry_open else None

    mode = cfg.mode.value
    # "Armed" means the first-time LIVE gate file is present, not merely
    # that config.mode is live. A live config without the arm file still
    # cannot start the systemd trader.
    armed = mode == Mode.live.value and not killed and is_live_armed(cfg.data_dir)
    max_pos = int(cfg.risk.max_concurrent_positions)
    positions_used = len(open_positions)
    configured_trade_risk_pct = float(cfg.sizing.risk_pct)
    configured_portfolio_risk_pct = float(cfg.risk.max_portfolio_risk_pct)
    isolated_leverage_warning = False
    approx_liquidation_distance_pct: float | None = None
    mt = str(cfg.exchange.market_type).lower()
    mm = str(getattr(cfg, "margin_mode", "") or "").lower()
    lev = int(getattr(cfg, "leverage", 1) or 1)
    if mt == "usdt_swap" and mm == "isolated" and lev >= 3:
        from signalpilot.risk.liquidation import (
            liquidation_distance_pct,
            resolve_mmr,
        )
        from signalpilot.risk.settings import load_risk_settings

        settings = load_risk_settings()
        # Hypothetical unit entry; distance is leverage/config based, not live mark.
        approx_liquidation_distance_pct = liquidation_distance_pct(
            entry=1.0,
            leverage=lev,
            side="long",
            fee_pct_per_side=settings.fee_pct_per_side,
            mmr=resolve_mmr(None),
        )
        isolated_leverage_warning = approx_liquidation_distance_pct is not None
    return {
        "emerg_level": int(emerg.level),
        "emerg_reason": emerg.reason,
        "entry_gate_open": entry_open,
        "entry_gate_reason": entry_reason,
        "entry_filter_block": filter_block,
        "open_positions_count": len(open_positions),
        "protected_count": protected,
        "unresolved_unknown": unresolved_unknown,
        "critical_count": critical,
        "reconcile_state": reconcile_state,
        "armed_label": "armed" if armed else "disarmed",
        "unprotected_signals": guardian.unprotected,
        "positions_used": positions_used,
        "positions_cap": max_pos,
        "configured_trade_risk_pct": configured_trade_risk_pct,
        "configured_portfolio_risk_pct": configured_portfolio_risk_pct,
        "isolated_leverage_warning": isolated_leverage_warning,
        "approx_liquidation_distance_pct": approx_liquidation_distance_pct,
    }


def db_conn_for_cfg(cfg: AppConfig, data_dir: Any) -> sqlite3.Connection:
    path = cfg.db_path or data_dir / "signalpilot.db"
    conn = storage.connect(path)
    storage.init_schema(conn)
    return conn
