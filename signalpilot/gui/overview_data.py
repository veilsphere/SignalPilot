"""Read-only overview stats for amateur-friendly dashboard."""

from __future__ import annotations

import sqlite3
import time
from typing import Any

from fastapi import Request

from signalpilot.config import AppConfig, Mode
from signalpilot.envfile import load_env_file
from signalpilot.gui.connection import ProbeResult, probe_connections
from signalpilot.secrets import load_secrets


def beginner_stats(conn: sqlite3.Connection, *, session_pnl: float) -> dict[str, Any]:
    taken = int(
        conn.execute(
            "SELECT COUNT(*) AS n FROM processed_signals WHERE skip_reason IS NULL"
        ).fetchone()["n"]
    )
    skipped = int(
        conn.execute(
            "SELECT COUNT(*) AS n FROM processed_signals WHERE skip_reason IS NOT NULL"
        ).fetchone()["n"]
    )
    tp_hits = int(
        conn.execute(
            "SELECT COUNT(*) AS n FROM orders WHERE leg LIKE 'tp%' AND lower(status) IN "
            "('closed', 'filled', 'done') AND COALESCE(filled, 0) > 0"
        ).fetchone()["n"]
    )
    total_rows = int(
        conn.execute("SELECT COUNT(*) AS n FROM processed_signals").fetchone()["n"]
    )
    has_history = total_rows > 0
    profit = max(0.0, float(session_pnl))
    loss = max(0.0, -float(session_pnl))
    return {
        "signals_taken": taken,
        "signals_skipped": skipped,
        "tp_hits": tp_hits,
        "total_profit": profit,
        "total_loss": loss,
        "has_history": has_history,
        "losing_rounds": 1 if session_pnl < 0 and has_history else 0,
    }


def balance_summary(
    cfg: AppConfig,
    probe: ProbeResult | None,
    *,
    session_pnl: float = 0.0,
    equity_high_water: float | None = None,
    has_history: bool = False,
) -> dict[str, Any]:
    if cfg.mode == Mode.paper:
        if equity_high_water is not None:
            amount = float(equity_high_water)
        elif has_history and session_pnl:
            amount = float(cfg.paper.starting_balance_usdt) + float(session_pnl)
        else:
            return {
                "amount": None,
                "label_key": "balance_session_empty",
                "unavailable": True,
            }
        return {
            "amount": amount,
            "label_key": "balance_paper_observed",
            "unavailable": False,
        }
    amount: float | None = None
    if probe:
        for chk in probe.checks:
            if chk.get("name") == "exchange" and chk.get("ok"):
                detail = str(chk.get("detail") or "")
                if "USDT_balance=" in detail:
                    try:
                        frag = detail.split("USDT_balance=", 1)[1].split()[0]
                        amount = float(frag)
                    except (ValueError, IndexError):
                        amount = None
                break
    if amount is None:
        return {"amount": None, "label_key": "balance_unavailable", "unavailable": True}
    return {
        "amount": amount,
        "label_key": "balance_live_readonly",
        "unavailable": False,
    }


def connection_summaries(probe: ProbeResult | None) -> dict[str, Any]:
    if probe is None:
        return {
            "mtb": {"state": "checking", "detail_key": "conn_mtb_checking"},
            "exchange": {"state": "checking", "detail_key": "conn_exchange_checking"},
        }

    def _one(name: str) -> dict[str, Any]:
        for chk in probe.checks:
            if chk.get("name") == name:
                if chk.get("ok"):
                    return {"state": "ok", "detail_key": f"conn_{name}_ok"}
                return {"state": "down", "detail_key": f"conn_{name}_down"}
        return {"state": "down", "detail_key": f"conn_{name}_missing"}

    return {"mtb": _one("mtb"), "exchange": _one("exchange")}


_PROBE_TTL = 60.0


def probe_cached(request: Request, cfg: AppConfig, env_path: Any) -> ProbeResult:
    cache: dict[str, tuple[float, ProbeResult]] = getattr(
        request.app.state, "probe_cache", {}
    )
    key = f"{cfg.exchange.name}:{cfg.mode.value}:{cfg.exchange.market_type}"
    now = time.monotonic()
    hit = cache.get(key)
    if hit and now - hit[0] < _PROBE_TTL:
        return hit[1]
    load_env_file(env_path)
    secrets = load_secrets(require_mtb=False)
    result = probe_connections(cfg, secrets)
    cache[key] = (now, result)
    request.app.state.probe_cache = cache
    return result


def venue_setup_tip_key(cfg: AppConfig) -> str | None:
    """Operator tip for setup wizard — no scary engineer banners."""
    return setup_tip_key(cfg.exchange.name, cfg.exchange.market_type)


def setup_tip_key(venue: str, market_type: str) -> str | None:
    if venue == "kucoin":
        if market_type == "usdt_swap":
            return "tip_kucoin_swap"
        return "tip_kucoin_spot"
    return None


def queue_pending_count(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM signal_queue "
        "WHERE status IN ('pending', 'processing')"
    ).fetchone()
    return int(row["n"]) if row else 0


def simple_result_tiles(
    conn: sqlite3.Connection,
    *,
    session_pnl: float,
    stats: dict[str, Any],
    open_positions: int,
) -> dict[str, Any]:
    total_signals = int(
        conn.execute("SELECT COUNT(*) AS n FROM processed_signals").fetchone()["n"]
    )
    return {
        "total_profit": stats["total_profit"] if stats.get("has_history") else None,
        "session_pnl": session_pnl if stats.get("has_history") else None,
        "active_positions": open_positions,
        "queue_pending": queue_pending_count(conn),
        "signals_received": total_signals if total_signals else 0,
        "has_history": bool(stats.get("has_history")),
    }


def pro_quickstart_steps(
    *,
    connections: dict[str, Any],
    bot_running: bool,
    preset_selected: bool,
    masks: dict[str, str],
    cfg: AppConfig,
) -> list[dict[str, Any]]:
    has_mtb_key = bool(masks.get("SIGNALPILOT_MTB_API_KEY"))
    has_ex_keys = bool(masks.get("SIGNALPILOT_EXCHANGE_API_KEY")) and bool(
        masks.get("SIGNALPILOT_EXCHANGE_API_SECRET")
    )
    mtb_ok = connections.get("mtb", {}).get("state") == "ok"
    exch_ok = connections.get("exchange", {}).get("state") == "ok"
    if cfg.mode == Mode.paper and not has_ex_keys:
        exch_done = exch_ok
    else:
        exch_done = exch_ok and has_ex_keys
    return [
        {"key": "simple_setup_mtb", "done": mtb_ok and has_mtb_key},
        {"key": "simple_setup_exchange", "done": exch_done},
        {"key": "simple_setup_preset", "done": preset_selected},
        {"key": "simple_setup_start", "done": bot_running},
    ]


def watch_symbols(cfg: AppConfig, positions: list[dict[str, Any]]) -> list[str]:
    seen: list[str] = []
    for sym in cfg.signals.symbol_allow or []:
        if sym and sym not in seen:
            seen.append(sym)
    for p in positions:
        sym = str(p.get("symbol") or "")
        if sym and sym not in seen:
            seen.append(sym)
    return seen


def setup_checklist_steps(
    *,
    masks: dict[str, str],
    connections: dict[str, Any],
    bot_running: bool,
    preset_selected: bool,
) -> list[dict[str, Any]]:
    has_mtb_key = bool(masks.get("SIGNALPILOT_MTB_API_KEY"))
    has_ex_keys = bool(masks.get("SIGNALPILOT_EXCHANGE_API_KEY")) and bool(
        masks.get("SIGNALPILOT_EXCHANGE_API_SECRET")
    )
    mtb_ok = connections.get("mtb", {}).get("state") == "ok"
    exch_ok = connections.get("exchange", {}).get("state") == "ok"
    return [
        {"key": "simple_setup_mtb", "done": mtb_ok},
        {"key": "simple_setup_exchange", "done": exch_ok},
        {"key": "simple_setup_keys", "done": has_mtb_key and has_ex_keys},
        {"key": "simple_setup_preset", "done": preset_selected},
        {"key": "simple_setup_start", "done": bot_running},
    ]
