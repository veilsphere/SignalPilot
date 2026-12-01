"""Performance analytics HTTP API (read-only)."""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, HTTPException

router = APIRouter(prefix="/api/analytics", tags=["analytics"])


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
def analytics_exposure(db_path: str, venue: str = "paper") -> dict[str, Any]:
    from pathlib import Path

    from signalpilot.risk.portfolio import aggregate_exposure
    from signalpilot.storage import db as storage

    path = Path(db_path)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="db_not_found")
    conn = storage.connect(path)
    storage.init_schema(conn)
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
def analytics_portfolio(db_path: str, venues: str = "binance,kucoin") -> dict[str, Any]:
    from pathlib import Path

    from signalpilot.risk.portfolio_registry import PortfolioRiskRegistry
    from signalpilot.storage import db as storage

    path = Path(db_path)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="db_not_found")
    labels = [v.strip() for v in venues.split(",") if v.strip()]
    conn = storage.connect(path)
    storage.init_schema(conn)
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
def analytics_summary(db_path: str) -> dict[str, Any]:
    from pathlib import Path

    from signalpilot.storage import db as storage

    path = Path(db_path)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="db_not_found")
    conn = storage.connect(path)
    storage.init_schema(conn)
    try:
        return _metrics(conn)
    finally:
        conn.close()