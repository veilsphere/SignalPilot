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
            "SELECT COUNT(*) AS n FROM orders WHERE leg = 'tp' AND lower(status) IN "
            "('closed', 'filled', 'done', 'canceled')"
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


def balance_summary(cfg: AppConfig, probe: ProbeResult | None) -> dict[str, Any]:
    if cfg.mode == Mode.paper:
        amount = float(cfg.paper.starting_balance_usdt)
        return {
            "amount": amount,
            "label_key": "balance_paper_simulated",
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