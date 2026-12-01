"""Performance analytics HTTP API (read-only)."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request

from signalpilot.gui.configio import load_app_config
from signalpilot.storage import db as storage

router = APIRouter(prefix="/api/analytics", tags=["analytics"])


def _app_db_path(request: Request) -> Path:
    """Use the dashboard's configured database only — never a client-supplied path."""
    data_dir = Path(request.app.state.data_dir)
    cfg_path = Path(request.app.state.config_path)
    cfg = load_app_config(cfg_path if cfg_path.is_file() else None)
    return Path(cfg.db_path or (data_dir / "signalpilot.db"))


def _connect_app_db(request: Request) -> sqlite3.Connection:
    path = _app_db_path(request)
    conn = storage.connect(path)
    storage.init_schema(conn)
    return conn


def _metrics(conn: sqlite3.Connection) -> dict[str, Any]:
    orders = conn.execute("SELECT status, COUNT(*) AS c FROM orders GROUP BY status").fetchall()
    positions = conn.execute(
        "SELECT status, COUNT(*) AS c FROM positions GROUP BY status"
    ).fetchall()
    reject = conn.execute(
        "SELECT COUNT(*) FROM risk_audit WHERE action LIKE '%reject%' OR action = 'RISK_REJECTED'"
    ).fetchone()
    unprot = conn.execute(
        "SELECT COUNT(*) FROM positions WHERE status = 'UNPROTECTED'"
    ).fetchone()
    return {
        "orders_by_status": {r["status"]: r["c"] for r in orders},
        "positions_by_status": {r["status"]: r["c"] for r in positions},
        "risk_rejections": int(reject[0]) if reject else 0,
        "unprotected_positions": int(unprot[0]) if unprot else 0,
        "order_reject_rate": 0.0,
    }


@router.get("/exposure")
def analytics_exposure(request: Request, venue: str = "paper") -> dict[str, Any]:
    from signalpilot.risk.portfolio import aggregate_exposure

    conn = _connect_app_db(request)
    try:
        exp = aggregate_exposure(conn, venue=venue)
        return {
            "venue": exp.venue,
            "open_positions": exp.open_positions,
            "total_notional_usdt": exp.total_notional_usdt,
            "unprotected": exp.unprotected,
        }
    finally:
        conn.close()


@router.get("/portfolio")
def analytics_portfolio(request: Request, venues: str = "binance,kucoin") -> dict[str, Any]:
    from signalpilot.risk.portfolio_registry import PortfolioRiskRegistry

    labels = [v.strip() for v in venues.split(",") if v.strip()]
    conn = _connect_app_db(request)
    try:
        reg = PortfolioRiskRegistry()
        reg.refresh_labels(conn, labels)
        return {
            "venues": reg.as_dict(),
            "total_notional_usdt": reg.total_notional_usdt(),
            "total_unprotected": reg.total_unprotected(),
        }
    finally:
        conn.close()


@router.get("/summary")
def analytics_summary(request: Request) -> dict[str, Any]:
    conn = _connect_app_db(request)
    try:
        return _metrics(conn)
    finally:
        conn.close()
