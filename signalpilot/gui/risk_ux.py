"""Dashboard risk UX: header indicators, breakdown, timeline, redacted export."""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import UTC, datetime
from typing import Any

from signalpilot.config import AppConfig
from signalpilot.gui.botctl import BotStatus
from signalpilot.risk.settings import load_risk_settings
from signalpilot.storage import db as storage

TIMELINE_STEPS = (
    "received",
    "validated",
    "sized",
    "reserved",
    "sent",
    "filled",
    "protected",
    "closed",
)

_SECRET_HINTS = (
    "secret",
    "token",
    "password",
    "api_key",
    "apikey",
    "passphrase",
    "private_key",
    "authorization",
    "cookie",
)

_LOCAL_RISK_REASONS = frozenset(
    {
        "max_portfolio_risk_pct",
        "max_total_open_risk",
        "BELOW_MIN_RISK",
        "BELOW_MIN_LOT",
        "below_min_amount",
        "below_min_size",
        "below_min_cost",
        "unverified_equity",
        "stale_equity",
        "invalid_equity",
        "margin_exceeds_equity",
        "insufficient_available_margin",
        "insufficient_free_margin",
    }
)


def _now() -> datetime:
    return datetime.now(UTC)


def _parse_ts(raw: object) -> datetime | None:
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt
    except ValueError:
        return None


def _age_seconds(raw: object) -> float | None:
    dt = _parse_ts(raw)
    if dt is None:
        return None
    return max(0.0, (_now() - dt).total_seconds())


def environment_label(mode: str) -> str:
    value = (mode or "paper").strip().lower()
    if value == "live":
        return "LIVE"
    if value == "testnet":
        return "DEMO"
    if value == "shadow":
        return "DEMO"
    return "PAPER"


def header_indicators(
    *,
    cfg: AppConfig,
    bot: BotStatus,
    glance: dict[str, Any] | None,
    conn: sqlite3.Connection | None,
) -> dict[str, Any]:
    glance = glance or {}
    as_of = _now().isoformat().replace("+00:00", "Z")
    last_sync = None
    if conn is not None:
        try:
            last_sync = storage.max_site_updated_at(conn)
        except Exception:  # noqa: BLE001
            last_sync = None
    age = _age_seconds(last_sync)
    # A02/A08: Separate signal feed freshness from reconciliation and entry gate; never green on
    # unknown/timeout.
    fresh_limit = 300 if bot.running else 900
    if last_sync is None or age is None:
        signal_feed_state = "unknown"
    elif age < fresh_limit:
        signal_feed_state = "healthy"
    else:
        signal_feed_state = "stale"
    feed_healthy = signal_feed_state == "healthy"

    rec_raw = str(glance.get("reconcile_state") or "unknown").strip().lower()
    if rec_raw == "ok":
        reconcile_state = "healthy"
    elif rec_raw == "pending":
        reconcile_state = "degraded"
    else:
        reconcile_state = "unknown"

    gate_open_raw = glance.get("entry_gate_open")
    killed = bool(glance.get("killed"))
    if gate_open_raw is None:
        entry_gate_state = "unknown"
    elif bool(gate_open_raw) and not killed:
        entry_gate_state = "open"
    else:
        entry_gate_state = "blocked"

    # Fail closed: orders are only allowed when entry gate is explicitly open, not killed, and
    # reconcile is not unknown.
    orders_allowed = entry_gate_state == "open" and not killed and reconcile_state != "unknown"
    status_reliable = reconcile_state == "healthy" and signal_feed_state != "unknown"

    unprotected = 0
    open_n = int(glance.get("open_positions_count") or 0)
    prot_n = int(glance.get("protected_count") or 0)
    if open_n:
        unprotected = max(0, open_n - prot_n)
    mode = cfg.mode.value
    env = environment_label(mode)
    account_scope = f"{cfg.exchange.name}:{mode}:{cfg.exchange.market_type}"
    return {
        "as_of": as_of,
        "account_scope": account_scope,
        "environment": env,
        "environment_kind": "live" if env == "LIVE" else "paper",
        "mode": mode,
        "broker": cfg.exchange.name,
        "account_alias": f"{cfg.exchange.name}-{mode}",
        "last_sync_at": last_sync,
        "last_sync_age_s": None if age is None else int(age),
        "engine_status": "running" if bot.running else "stopped",
        "entry_pause": entry_gate_state != "open",
        "entry_pause_reason": glance.get("entry_gate_reason") or "",
        "entry_gate_state": entry_gate_state,
        "reconcile_state": reconcile_state,
        "signal_feed_state": signal_feed_state,
        "status_reliable": status_reliable,
        "protection_ok": unprotected == 0,
        "unprotected_count": unprotected,
        "signal_feed_healthy": feed_healthy,
        "orders_allowed": orders_allowed,
    }


def _equity_guess(cfg: AppConfig, balance: dict[str, Any] | None) -> float:
    if balance and balance.get("amount") is not None:
        try:
            amount = float(balance["amount"])
            if amount > 0:
                return amount
        except (TypeError, ValueError):
            pass
    return 0.0


def risk_first_screen(
    conn: sqlite3.Connection,
    *,
    cfg: AppConfig,
    glance: dict[str, Any] | None,
    balance: dict[str, Any] | None,
) -> dict[str, Any]:
    settings = load_risk_settings()
    equity = _equity_guess(cfg, balance)
    cap_pct = min(float(settings.max_total_open_risk_pct), float(cfg.risk.max_portfolio_risk_pct))
    cap_usdt = equity * cap_pct / 100.0 if equity > 0 else 0.0
    positions = storage.list_open_positions(conn)
    pending_orders = [
        o
        for o in storage.list_orders_with_status(conn, "open")
        + storage.list_orders_with_status(conn, "pending")
        if str(o.get("leg") or "") == "entry"
    ]
    filled_n = len(positions)
    pending_n = len(pending_orders)
    unprotected = sum(1 for p in positions if not p.get("has_stop"))
    snaps = storage.list_decision_snapshots(conn, limit=1)
    latest = snaps[0] if snaps else None
    used_usdt = 0.0
    pending_usdt = 0.0
    if latest:
        used_usdt = float(latest.get("open_risk_usdt") or 0.0)
        pending_usdt = float(latest.get("pending_risk_usdt") or 0.0)
        if latest.get("budget_usdt"):
            cap_usdt = float(latest["budget_usdt"])
        if latest.get("equity_usdt"):
            equity = float(latest["equity_usdt"] or equity)
    used_pct = (used_usdt + pending_usdt) / equity * 100.0 if equity > 0 else 0.0
    remaining = max(0.0, cap_usdt - used_usdt - pending_usdt)
    remaining_pct = remaining / equity * 100.0 if equity > 0 else 0.0
    risk_known = bool(
        latest
        and latest.get("open_risk_usdt") is not None
        and latest.get("pending_risk_usdt") is not None
    ) or (not latest and filled_n == 0 and pending_n == 0)
    snapshot_at = (latest or {}).get("created_at")
    snapshot_age_s = _age_seconds(snapshot_at)
    snapshot_stale = bool(snapshot_age_s is not None and snapshot_age_s > 600)
    return {
        "as_of": _now().isoformat().replace("+00:00", "Z"),
        "account_scope": f"{cfg.exchange.name}:{cfg.mode.value}:{cfg.exchange.market_type}",
        "mode": cfg.mode.value,
        "exchange": cfg.exchange.name,
        "risk_known": risk_known,
        "snapshot_at": snapshot_at,
        "snapshot_age_s": None if snapshot_age_s is None else int(snapshot_age_s),
        "snapshot_stale": snapshot_stale,
        "equity_usdt": equity,
        "used_usdt": used_usdt + pending_usdt,
        "used_pct": used_pct,
        "cap_usdt": cap_usdt,
        "cap_pct": cap_pct,
        "remaining_usdt": remaining,
        "remaining_pct": remaining_pct,
        "pending_exposure": pending_n,
        "filled_exposure": filled_n,
        "pending_usdt": pending_usdt,
        "filled_usdt": used_usdt,
        "unprotected_count": unprotected,
        "latest_decision": (latest or {}).get("outcome") or "—",
        "latest_reason": (latest or {}).get("reason") or "—",
        "latest_signal_id": (latest or {}).get("signal_id"),
        "latest_correlation_id": (latest or {}).get("correlation_id"),
    }


def risk_breakdown(
    conn: sqlite3.Connection,
    *,
    cfg: AppConfig | None = None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    as_of = _now().isoformat().replace("+00:00", "Z")
    snaps = storage.list_decision_snapshots(conn, limit=1)
    snapshot_at = (snaps[0] or {}).get("created_at") if snaps else None
    contributors: dict[str, Any] = {}
    if snaps:
        raw = snaps[0].get("contributors_json") or "{}"
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                contributors = parsed
        except json.JSONDecodeError:
            contributors = {}
    positions = {p["signal_id"]: p for p in storage.list_open_positions(conn)}
    signal_ids = list(
        dict.fromkeys(list(positions.keys()) + list(contributors.get("signal_ids") or []))
    )
    open_total_raw = contributors.get("open")
    open_total: float | None = None
    if open_total_raw is not None:
        try:
            val = float(open_total_raw)
            if val > 0:
                open_total = val
        except (TypeError, ValueError):
            open_total = None
    per_est = (
        (open_total / max(1, len(signal_ids))) if (signal_ids and open_total is not None) else None
    )
    scope = f"{cfg.exchange.name}:{cfg.mode.value}:{cfg.exchange.market_type}" if cfg else ""
    for sid in signal_ids:
        pos = positions.get(sid) or {}
        pos_risk_raw = pos.get("risk_usdt")
        contrib: float | None = None
        risk_source = "unknown"
        is_estimate = False
        risk_known = False
        reason = "insufficient_position_risk_data"
        if pos_risk_raw is not None:
            try:
                contrib = float(pos_risk_raw)
                risk_source = "position"
                is_estimate = False
                risk_known = True
                reason = "position_snapshot"
            except (TypeError, ValueError):
                contrib = None
        if contrib is None and per_est is not None:
            contrib = per_est
            risk_source = "estimate"
            is_estimate = True
            risk_known = False
            reason = "allocated_from_aggregate_snapshot"
        rows.append(
            {
                "signal_id": sid,
                "symbol": pos.get("symbol") or "",
                "kind": "position" if pos else "reservation",
                "contribution_usdt": contrib,
                "risk_source": risk_source,
                "is_estimate": is_estimate,
                "risk_known": risk_known,
                "reason": reason,
                "snapshot_at": snapshot_at,
                "as_of": as_of,
                "account_scope": scope,
                "exchange": cfg.exchange.name if cfg else "",
                "mode": cfg.mode.value if cfg else "",
                "href": f"/system/positions?signal_id={sid}"
                if pos
                else f"/system/orders?signal_id={sid}",
            }
        )
    rows.sort(
        key=lambda r: (r["contribution_usdt"] is not None, float(r["contribution_usdt"] or 0.0)),
        reverse=True,
    )
    return rows


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if any(hint in lowered for hint in _SECRET_HINTS):
                continue
            out[str(key)] = _redact(item)
        return out
    if isinstance(value, list):
        return [_redact(item) for item in value]
    if isinstance(value, str):
        lowered = value.lower()
        if any(hint in lowered for hint in ("bearer ", "api_key=", "token=")):
            return "[redacted]"
    return value


def redacted_risk_export(
    conn: sqlite3.Connection,
    *,
    cfg: AppConfig,
    glance: dict[str, Any] | None,
    balance: dict[str, Any] | None,
    bot: BotStatus,
) -> dict[str, Any]:
    payload = {
        "environment": environment_label(cfg.mode.value),
        "mode": cfg.mode.value,
        "broker": cfg.exchange.name,
        "header": header_indicators(cfg=cfg, bot=bot, glance=glance, conn=conn),
        "risk": risk_first_screen(conn, cfg=cfg, glance=glance, balance=balance),
        "breakdown": risk_breakdown(conn, cfg=cfg),
        "snapshots": storage.list_decision_snapshots(conn, limit=50),
    }
    return _redact(payload)


def _step_state(done: bool, skipped: bool) -> str:
    if skipped:
        return "skipped"
    if done:
        return "done"
    return "pending"


def build_timeline_row(
    conn: sqlite3.Connection,
    row: dict[str, Any],
) -> dict[str, Any]:
    sid = str(row.get("id") or "")
    skip = (row.get("skip_reason") or "").strip()
    snaps = storage.list_decision_snapshots(conn, signal_id=sid, limit=5)
    snap = snaps[0] if snaps else None
    orders = conn.execute(
        "SELECT leg, status FROM orders WHERE signal_id = ? ORDER BY rowid ASC",
        (sid,),
    ).fetchall()
    order_rows = [dict(o) for o in orders]
    pos = conn.execute(
        "SELECT status, has_stop, qty FROM positions WHERE signal_id = ?",
        (sid,),
    ).fetchone()
    pos_d = dict(pos) if pos else None
    received = True
    validated = not skip or skip not in {
        "invalid_account_risk",
        "unknown_side",
        "no_entry",
        "no_stop",
    }
    sized = bool(snap) and (
        snap.get("qty_after_rounding") is not None or snap.get("outcome") == "accepted"
    )
    reserved = bool(snap) and snap.get("outcome") in {"accepted", "reserved", "rejected"}
    sent = any(str(o.get("leg")) == "entry" for o in order_rows)
    filled = bool(pos_d) or any(
        str(o.get("leg")) == "entry" and str(o.get("status")) in {"filled", "closed"}
        for o in order_rows
    )
    protected = bool(pos_d and pos_d.get("has_stop"))
    closed = bool(row.get("locally_closed")) or (
        pos_d is not None and str(pos_d.get("status") or "").lower() in {"closed", "flat"}
    )
    skipped_after = bool(skip) and not filled
    steps = {
        "received": _step_state(received, False),
        "validated": _step_state(validated, False),
        "sized": _step_state(sized, skipped_after and not sized),
        "reserved": _step_state(reserved and not skipped_after, skipped_after and not sent),
        "sent": _step_state(sent, skipped_after and not sent),
        "filled": _step_state(filled, skipped_after and not filled),
        "protected": _step_state(
            protected, (filled and not protected and closed) or (skipped_after and not filled)
        ),
        "closed": _step_state(closed, skipped_after and not filled),
    }
    if skip and not sized:
        steps["sized"] = "skipped"
        steps["reserved"] = "skipped"
        steps["sent"] = "skipped"
        steps["filled"] = "skipped"
        steps["protected"] = "skipped"
        steps["closed"] = "skipped"
    status = "skipped" if skip else ("closed" if closed else ("open" if filled else "pending"))
    return {
        "signal_id": sid,
        "symbol": row.get("symbol") or (snap or {}).get("symbol") or "",
        "side": row.get("side") or (snap or {}).get("side") or "",
        "mode": (snap or {}).get("mode") or "",
        "reason": skip or (snap or {}).get("reason") or "",
        "status": status,
        "first_seen_at": row.get("first_seen_at"),
        "last_seen_at": row.get("last_seen_at"),
        "steps": steps,
        "correlation_id": (snap or {}).get("correlation_id"),
        "local_risk_skip": skip in _LOCAL_RISK_REASONS,
    }


def signal_timeline(
    conn: sqlite3.Connection,
    *,
    symbol: str | None = None,
    mode: str | None = None,
    reason: str | None = None,
    status: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    rows = storage.fetch_all_processed(conn)
    out: list[dict[str, Any]] = []
    since_dt = _parse_ts(since)
    until_dt = _parse_ts(until)
    for row in rows:
        item = build_timeline_row(conn, row)
        if symbol and symbol.lower() not in str(item.get("symbol") or "").lower():
            continue
        if mode and str(item.get("mode") or "").lower() != mode.lower():
            continue
        if reason and reason.lower() not in str(item.get("reason") or "").lower():
            continue
        if status and str(item.get("status") or "").lower() != status.lower():
            continue
        seen = _parse_ts(item.get("last_seen_at") or item.get("first_seen_at"))
        if since_dt and seen and seen < since_dt:
            continue
        if until_dt and seen and seen > until_dt:
            continue
        out.append(item)
        if len(out) >= limit:
            break
    return out


def why_rejected(conn: sqlite3.Connection, signal_id: str) -> dict[str, Any] | None:
    snaps = storage.list_decision_snapshots(conn, signal_id=signal_id, limit=20)
    if not snaps:
        return None
    snap = dict(snaps[0])
    snap["immutable"] = True
    snap["read_only"] = True
    return _redact(snap)


def config_source_for(key: str, yaml_value: object) -> str:
    env_map = {
        "risk_pct": None,
        "max_portfolio_risk_pct": None,
        "default_risk_pct": "SIGNALPILOT_DEFAULT_RISK_PCT",
        "min_risk_pct": "SIGNALPILOT_MIN_RISK_PCT",
        "max_risk_pct": "SIGNALPILOT_MAX_RISK_PCT",
        "hard_max_risk_pct": "SIGNALPILOT_HARD_MAX_RISK_PCT",
        "max_total_open_risk_pct": "SIGNALPILOT_MAX_TOTAL_OPEN_RISK_PCT",
    }
    env_key = env_map.get(key)
    if env_key and os.environ.get(env_key):
        return "env"
    if yaml_value is not None:
        return "yaml"
    return "default"


def risk_editor_state(cfg: AppConfig, config_path: str | None = None) -> dict[str, Any]:
    del config_path
    settings = load_risk_settings()
    requested = float(cfg.sizing.risk_pct)
    hard = settings.user_hard_ceiling_pct
    yaml_hard = getattr(cfg.risk, "hard_max_risk_pct", None)
    if yaml_hard is not None:
        hard = min(hard, float(yaml_hard))
    effective = min(requested, float(settings.max_risk_pct), hard)
    preview_equity = 1000.0
    preview_risk_usdt = preview_equity * effective / 100.0
    return {
        "requested_risk_pct": requested,
        "effective_risk_pct": effective,
        "sources": {
            "risk_pct": config_source_for("risk_pct", cfg.sizing.risk_pct),
            "max_portfolio_risk_pct": config_source_for(
                "max_portfolio_risk_pct", cfg.risk.max_portfolio_risk_pct
            ),
            "min_risk_pct": config_source_for("min_risk_pct", settings.min_risk_pct),
            "max_risk_pct": config_source_for("max_risk_pct", settings.max_risk_pct),
            "hard_max_risk_pct": config_source_for("hard_max_risk_pct", yaml_hard),
        },
        "binding_limits": {
            "min_risk_pct": settings.min_risk_pct,
            "max_risk_pct": settings.max_risk_pct,
            "hard_max_risk_pct": hard,
            "ui_risk_pct": requested,
            "max_portfolio_risk_pct": cfg.risk.max_portfolio_risk_pct,
            "max_total_open_risk_pct": settings.max_total_open_risk_pct,
            "daily_loss_limit_pct": cfg.risk.daily_loss_limit_pct,
            "weekly_loss_limit_pct": cfg.risk.weekly_loss_limit_pct,
            "max_drawdown_pct": cfg.risk.max_drawdown_pct,
            "max_concurrent_positions": cfg.risk.max_concurrent_positions,
        },
        "preview": {
            "equity_usdt": preview_equity,
            "risk_pct": effective,
            "risk_usdt": preview_risk_usdt,
            "note": "simulated",
        },
        "environment": environment_label(cfg.mode.value),
        "mode": cfg.mode.value,
    }


def validate_risk_payload(payload: dict[str, Any]) -> str | None:
    try:
        risk_pct = float(payload.get("risk_pct"))
        leverage = int(payload.get("leverage"))
        max_portfolio = float(payload.get("max_portfolio_risk_pct"))
    except (TypeError, ValueError):
        return "risk_invalid"
    if risk_pct <= 0.0 or risk_pct > 5.0:
        return "risk_invalid"
    if leverage < 1 or leverage > 20:
        return "risk_invalid"
    if max_portfolio < 0.0 or max_portfolio > 100.0:
        return "risk_invalid"
    return None
