"""Exchange-sourced realized PnL sync, matching, and read helpers (GUI reporting only)."""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from signalpilot.exchange.kucoin import _unify_kucoin_symbol

logger = logging.getLogger(__name__)

_OPEN_STATUSES = ("open", "unprotected", "protected", "partially_closed")
_HISTORY_PATH = "/api/v1/history-positions"
_POSITIONS_PATH = "/api/v1/positions"
_MAX_SYNC_PAGES = 20
_PAGE_LIMIT = 200


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        return row is not None
    except Exception:  # noqa: BLE001
        return False


def ensure_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS exchange_closed_positions (
            close_id TEXT PRIMARY KEY,
            symbol TEXT,
            venue_symbol TEXT,
            side TEXT,
            pnl REAL,
            trade_fee REAL,
            funding_fee REAL,
            open_price REAL,
            close_price REAL,
            open_time_ms INTEGER,
            close_time_ms INTEGER,
            signal_id TEXT,
            match_delta_s REAL,
            synced_at TEXT
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_exchange_closed_signal_id "
        "ON exchange_closed_positions(signal_id)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS exchange_pnl_meta (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            last_sync_at TEXT,
            last_sync_error TEXT
        )
        """
    )
    conn.execute(
        "INSERT OR IGNORE INTO exchange_pnl_meta(id, last_sync_at, last_sync_error) "
        "VALUES (1, NULL, NULL)"
    )
    conn.commit()


def _meta_get(conn: sqlite3.Connection) -> dict[str, str | None]:
    if not _table_exists(conn, "exchange_pnl_meta"):
        return {"last_sync_at": None, "last_sync_error": None}
    try:
        row = conn.execute(
            "SELECT last_sync_at, last_sync_error FROM exchange_pnl_meta WHERE id = 1"
        ).fetchone()
        if row is None:
            return {"last_sync_at": None, "last_sync_error": None}
        return {
            "last_sync_at": row["last_sync_at"],
            "last_sync_error": row["last_sync_error"],
        }
    except Exception:  # noqa: BLE001
        return {"last_sync_at": None, "last_sync_error": None}


def _meta_set(
    conn: sqlite3.Connection, *, last_sync_at: str | None, last_sync_error: str | None
) -> None:
    ensure_table(conn)
    conn.execute(
        "UPDATE exchange_pnl_meta SET last_sync_at=?, last_sync_error=? WHERE id=1",
        (last_sync_at, last_sync_error),
    )
    conn.commit()


def _iso_to_ms(iso: str | None) -> int | None:
    if not iso:
        return None
    try:
        text = str(iso).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:  # noqa: BLE001
        return None


def _ms_to_iso(ms: int | None) -> str | None:
    if ms is None:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).isoformat()
    except Exception:  # noqa: BLE001
        return None


def _side_compatible(db_side: str | None, exch_side: str | None) -> bool:
    if not db_side:
        return True
    db = str(db_side).strip().lower()
    ex = str(exch_side or "").strip().upper()
    if ex == "LONG":
        return db in ("long", "buy")
    if ex == "SHORT":
        return db in ("short", "sell")
    return True


def _parse_history_item(item: dict[str, Any], *, synced_at: str) -> dict[str, Any]:
    venue_sym = str(item.get("symbol") or "")
    display = _unify_kucoin_symbol(venue_sym, futures=True) or venue_sym
    return {
        "close_id": str(item.get("closeId") or item.get("close_id") or ""),
        "symbol": display,
        "venue_symbol": venue_sym,
        "side": str(item.get("side") or ""),
        "pnl": float(item.get("pnl") or 0.0),
        "trade_fee": float(item.get("tradeFee") or 0.0),
        "funding_fee": float(item.get("fundingFee") or 0.0),
        "open_price": float(item.get("openPrice") or 0.0),
        "close_price": float(item.get("closePrice") or 0.0),
        "open_time_ms": int(item.get("openTime") or 0),
        "close_time_ms": int(item.get("closeTime") or 0),
        "synced_at": synced_at,
    }


def sync_exchange_pnl(
    conn: sqlite3.Connection,
    adapter: Any,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Pull history-positions from the exchange, upsert, then match to signals."""
    ensure_table(conn)
    synced_at = (now or datetime.now(timezone.utc)).isoformat()
    inserted = 0
    try:
        page_id = 1
        total_page = 1
        while page_id <= total_page and page_id <= _MAX_SYNC_PAGES:
            payload = adapter._request(  # noqa: SLF001 — venue read API
                "GET",
                _HISTORY_PATH,
                params={"limit": _PAGE_LIMIT, "pageId": page_id},
            )
            total_page = int(payload.get("totalPage") or 1)
            for item in payload.get("items") or []:
                row = _parse_history_item(item, synced_at=synced_at)
                if not row["close_id"]:
                    continue
                conn.execute(
                    """
                    INSERT INTO exchange_closed_positions (
                        close_id, symbol, venue_symbol, side, pnl, trade_fee, funding_fee,
                        open_price, close_price, open_time_ms, close_time_ms,
                        signal_id, match_delta_s, synced_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?)
                    ON CONFLICT(close_id) DO UPDATE SET
                        symbol=excluded.symbol,
                        venue_symbol=excluded.venue_symbol,
                        side=excluded.side,
                        pnl=excluded.pnl,
                        trade_fee=excluded.trade_fee,
                        funding_fee=excluded.funding_fee,
                        open_price=excluded.open_price,
                        close_price=excluded.close_price,
                        open_time_ms=excluded.open_time_ms,
                        close_time_ms=excluded.close_time_ms,
                        synced_at=excluded.synced_at
                    """,
                    (
                        row["close_id"],
                        row["symbol"],
                        row["venue_symbol"],
                        row["side"],
                        row["pnl"],
                        row["trade_fee"],
                        row["funding_fee"],
                        row["open_price"],
                        row["close_price"],
                        row["open_time_ms"],
                        row["close_time_ms"],
                        row["synced_at"],
                    ),
                )
                inserted += 1
            page_id += 1
        conn.commit()
        match(conn)
        _meta_set(conn, last_sync_at=synced_at, last_sync_error=None)
        return {"ok": True, "rows": inserted, "synced_at": synced_at}
    except Exception as exc:  # noqa: BLE001
        err = f"{type(exc).__name__}: {exc}"
        logger.warning("exchange pnl sync failed: %s", err)
        try:
            _meta_set(conn, last_sync_at=_meta_get(conn).get("last_sync_at"), last_sync_error=err)
        except Exception:  # noqa: BLE001
            pass
        return {"ok": False, "error": err}


def match(
    conn: sqlite3.Connection, *, window_s: float = 90.0, wide_window_s: float = 600.0
) -> int:
    """Two passes: nearest-first within ``window_s``; then a wider window that only
    accepts pairs that are the unique candidate on BOTH sides (no ambiguity)."""
    n = _match_pass(conn, window_s=window_s, unique_only=False)
    n += _match_pass(conn, window_s=wide_window_s, unique_only=True)
    return n


def _match_pass(conn: sqlite3.Connection, *, window_s: float, unique_only: bool) -> int:
    """Greedy one-to-one match closed DB positions to exchange rows by close time."""
    if not _table_exists(conn, "exchange_closed_positions"):
        return 0
    marks = ",".join("?" for _ in _OPEN_STATUSES)
    matched_sids = {
        str(r[0])
        for r in conn.execute(
            "SELECT signal_id FROM exchange_closed_positions "
            "WHERE signal_id IS NOT NULL AND signal_id != ''"
        ).fetchall()
    }
    pos_rows = conn.execute(
        f"""
        SELECT p.signal_id, p.symbol, p.side, p.updated_at
        FROM positions p
        WHERE LOWER(COALESCE(p.status,'')) NOT IN ({marks})
          AND p.signal_id NOT IN (
            SELECT signal_id FROM exchange_closed_positions
            WHERE signal_id IS NOT NULL AND signal_id != ''
          )
        """,
        _OPEN_STATUSES,
    ).fetchall()
    exch_rows = conn.execute(
        """
        SELECT close_id, symbol, side, close_time_ms
        FROM exchange_closed_positions
        WHERE signal_id IS NULL OR signal_id = ''
        """
    ).fetchall()
    candidates: list[tuple[float, str, str]] = []
    window_ms = window_s * 1000.0
    for pr in pos_rows:
        sid = str(pr["signal_id"])
        if sid in matched_sids:
            continue
        close_ms = _iso_to_ms(pr["updated_at"])
        if close_ms is None:
            continue
        psym = str(pr["symbol"] or "")
        for er in exch_rows:
            eid = str(er["close_id"])
            if str(er["symbol"] or "") != psym:
                continue
            ect = er["close_time_ms"]
            if ect is None:
                continue
            delta_ms = abs(int(ect) - close_ms)
            if delta_ms > window_ms:
                continue
            if not _side_compatible(pr["side"], er["side"]):
                continue
            candidates.append((delta_ms, sid, eid))
    if unique_only:
        sid_counts: dict[str, int] = {}
        eid_counts: dict[str, int] = {}
        for _d, sid, eid in candidates:
            sid_counts[sid] = sid_counts.get(sid, 0) + 1
            eid_counts[eid] = eid_counts.get(eid, 0) + 1
        candidates = [
            c for c in candidates if sid_counts[c[1]] == 1 and eid_counts[c[2]] == 1
        ]
    candidates.sort(key=lambda t: t[0])
    used_sid: set[str] = set()
    used_eid: set[str] = set()
    n = 0
    for delta_ms, sid, eid in candidates:
        if sid in used_sid or eid in used_eid:
            continue
        used_sid.add(sid)
        used_eid.add(eid)
        conn.execute(
            """
            UPDATE exchange_closed_positions
            SET signal_id=?, match_delta_s=?
            WHERE close_id=?
            """,
            (sid, delta_ms / 1000.0, eid),
        )
        n += 1
    if n:
        conn.commit()
    return n


def pnl_by_signal(conn: sqlite3.Connection, ids: list[str]) -> dict[str, dict[str, Any]]:
    if not ids or not _table_exists(conn, "exchange_closed_positions"):
        return {}
    marks = ",".join("?" for _ in ids)
    try:
        cur = conn.execute(
            f"""
            SELECT signal_id, pnl, trade_fee, funding_fee, close_price, close_time_ms
            FROM exchange_closed_positions
            WHERE signal_id IN ({marks})
            """,
            ids,
        )
    except Exception:  # noqa: BLE001
        return {}
    out: dict[str, dict[str, Any]] = {}
    for row in cur.fetchall():
        sid = str(row["signal_id"])
        out[sid] = {
            "pnl": float(row["pnl"] or 0.0),
            "trade_fee": float(row["trade_fee"] or 0.0),
            "funding_fee": float(row["funding_fee"] or 0.0),
            "close_price": float(row["close_price"] or 0.0),
            "close_time_ms": row["close_time_ms"],
        }
    return out


def _week_start_utc(now: datetime) -> datetime:
    utc = now.astimezone(timezone.utc)
    monday = utc - timedelta(days=utc.weekday())
    return monday.replace(hour=0, minute=0, second=0, microsecond=0)


def _empty_summary(*, synced: bool = False) -> dict[str, Any]:
    meta = {"last_sync_at": None, "last_sync_error": None}
    return {
        "synced": synced,
        "last_sync_at": meta["last_sync_at"],
        "last_sync_error": meta["last_sync_error"],
        "total_pnl": 0.0,
        "n": 0,
        "wins": 0,
        "losses": 0,
        "profit_sum": 0.0,
        "loss_sum": 0.0,
        "week_pnl": 0.0,
        "week_n": 0,
        "week_start": None,
        "day_pnl": 0.0,
        "first_close_at": None,
        "series": [],
        "hourly": [],
        "daily": [],
    }


def realized_summary(
    conn: sqlite3.Connection, now: datetime | None = None
) -> dict[str, Any]:
    if not _table_exists(conn, "exchange_closed_positions"):
        return _empty_summary(synced=False)
    meta = _meta_get(conn)
    synced = bool(meta.get("last_sync_at"))
    now_dt = now or datetime.now(timezone.utc)
    week_start = _week_start_utc(now_dt)
    week_start_ms = int(week_start.timestamp() * 1000)
    try:
        rows = conn.execute(
            """
            SELECT pnl, close_time_ms
            FROM exchange_closed_positions
            WHERE pnl IS NOT NULL
            ORDER BY close_time_ms ASC
            """
        ).fetchall()
    except Exception:  # noqa: BLE001
        return _empty_summary(synced=False)

    total_pnl = 0.0
    wins = losses = 0
    profit_sum = loss_sum = 0.0
    week_pnl = 0.0
    week_n = 0
    day_pnl = 0.0
    today_start = now_dt.astimezone(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    today_ms = int(today_start.timestamp() * 1000)
    series: list[dict[str, Any]] = []
    cum = 0.0
    first_close_at: str | None = None
    hourly_buckets: dict[str, dict[str, Any]] = {}
    daily_buckets: dict[str, dict[str, Any]] = {}

    for row in rows:
        pnl = float(row["pnl"] or 0.0)
        ct = row["close_time_ms"]
        if ct is None:
            continue
        ct = int(ct)
        if first_close_at is None:
            first_close_at = _ms_to_iso(ct)
        total_pnl += pnl
        if pnl > 0:
            wins += 1
            profit_sum += pnl
        elif pnl < 0:
            losses += 1
            loss_sum += pnl
        if ct >= week_start_ms:
            week_pnl += pnl
            week_n += 1
        if ct >= today_ms:
            day_pnl += pnl
        cum += pnl
        series.append({"t_iso": _ms_to_iso(ct), "cum_pnl": cum})

        close_dt = datetime.fromtimestamp(ct / 1000.0, tz=timezone.utc)
        hour_key = close_dt.replace(minute=0, second=0, microsecond=0).isoformat()
        day_key = close_dt.strftime("%Y-%m-%d")
        hb = hourly_buckets.setdefault(hour_key, {"hour_iso": hour_key, "n": 0, "pnl": 0.0})
        hb["n"] += 1
        hb["pnl"] += pnl
        db = daily_buckets.setdefault(
            day_key,
            {"date": day_key, "n": 0, "pnl": 0.0, "wins": 0, "losses": 0},
        )
        db["n"] += 1
        db["pnl"] += pnl
        if pnl > 0:
            db["wins"] += 1
        elif pnl < 0:
            db["losses"] += 1

    hourly_cutoff = now_dt.astimezone(timezone.utc) - timedelta(hours=24)
    hourly = []
    for k, v in sorted(hourly_buckets.items()):
        try:
            hdt = datetime.fromisoformat(k)
            if hdt.tzinfo is None:
                hdt = hdt.replace(tzinfo=timezone.utc)
            if hdt >= hourly_cutoff:
                hourly.append(v)
        except Exception:  # noqa: BLE001
            continue

    daily: list[dict[str, Any]] = []
    for i in range(6, -1, -1):
        day = (now_dt.astimezone(timezone.utc) - timedelta(days=i)).strftime("%Y-%m-%d")
        daily.append(
            daily_buckets.get(
                day,
                {"date": day, "n": 0, "pnl": 0.0, "wins": 0, "losses": 0},
            )
        )

    return {
        "synced": synced,
        "last_sync_at": meta.get("last_sync_at"),
        "last_sync_error": meta.get("last_sync_error"),
        "total_pnl": total_pnl,
        "n": len(rows),
        "wins": wins,
        "losses": losses,
        "profit_sum": profit_sum,
        "loss_sum": loss_sum,
        "week_pnl": week_pnl,
        "week_n": week_n,
        "week_start": week_start.date().isoformat(),
        "day_pnl": day_pnl,
        "first_close_at": first_close_at,
        "series": series,
        "hourly": hourly,
        "daily": daily,
    }


def tp_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    try:
        tp_fills = int(
            conn.execute(
                "SELECT COUNT(*) FROM orders WHERE leg LIKE 'tp%' AND "
                "lower(status) IN ('closed', 'filled', 'done') AND COALESCE(filled, 0) > 0"
            ).fetchone()[0]
        )
        marks = ",".join("?" for _ in _OPEN_STATUSES)
        positions_closed_filled = int(
            conn.execute(
                f"""
                SELECT COUNT(*) FROM positions p
                WHERE LOWER(COALESCE(p.status,'')) NOT IN ({marks})
                  AND COALESCE((
                    SELECT MAX(filled) FROM orders o
                    WHERE o.signal_id = p.signal_id AND LOWER(COALESCE(o.leg,'')) = 'entry'
                  ), 0) > 0
                """,
                _OPEN_STATUSES,
            ).fetchone()[0]
        )
        positions_with_tp = int(
            conn.execute(
                """
                SELECT COUNT(DISTINCT signal_id) FROM orders
                WHERE leg LIKE 'tp%' AND lower(status) IN ('closed', 'filled', 'done')
                  AND COALESCE(filled, 0) > 0
                """
            ).fetchone()[0]
        )
    except Exception:  # noqa: BLE001
        return {
            "tp_fills": 0,
            "positions_closed_filled": 0,
            "positions_with_tp": 0,
            "tp_hit_rate": None,
        }
    rate: float | None = None
    if positions_closed_filled > 0:
        rate = positions_with_tp / positions_closed_filled * 100.0
    return {
        "tp_fills": tp_fills,
        "positions_closed_filled": positions_closed_filled,
        "positions_with_tp": positions_with_tp,
        "tp_hit_rate": rate,
    }


def history_pnl_summary(conn: sqlite3.Connection, rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Per-row PnL for the visible page plus ALL-TIME totals over every matched close."""
    ids = [str(r["signal_id"]) for r in rows if not r.get("never_filled")]
    by_sig = pnl_by_signal(conn, ids)
    total = 0.0
    wins = losses = n = unmatched = 0
    if _table_exists(conn, "exchange_closed_positions"):
        try:
            for (pnl,) in conn.execute(
                "SELECT pnl FROM exchange_closed_positions "
                "WHERE signal_id IS NOT NULL AND signal_id != '' AND pnl IS NOT NULL"
            ).fetchall():
                v = float(pnl)
                total += v
                n += 1
                wins += 1 if v > 0 else 0
                losses += 1 if v < 0 else 0
            marks = ",".join("?" for _ in _OPEN_STATUSES)
            unmatched = int(
                conn.execute(
                    f"""
                    SELECT COUNT(*) FROM positions p
                    WHERE LOWER(COALESCE(p.status,'')) NOT IN ({marks})
                      AND EXISTS (SELECT 1 FROM orders o WHERE o.signal_id = p.signal_id
                                  AND LOWER(COALESCE(o.leg,'')) = 'entry'
                                  AND COALESCE(o.filled, 0) > 0)
                      AND p.signal_id NOT IN (
                        SELECT signal_id FROM exchange_closed_positions
                        WHERE signal_id IS NOT NULL AND signal_id != '')
                    """,
                    _OPEN_STATUSES,
                ).fetchone()[0]
            )
        except Exception:  # noqa: BLE001
            pass
    return {
        "total_pnl": total,
        "wins": wins,
        "losses": losses,
        "win_rate": (wins / n * 100.0) if n else None,
        "matched_n": n,
        "unmatched_n": unmatched,
        "by_signal": by_sig,
    }


def fetch_live_positions(adapter: Any) -> list[dict[str, Any]]:
    data = adapter._request("GET", _POSITIONS_PATH, params={})  # noqa: SLF001
    if isinstance(data, list):
        return data
    return list(data.get("items") or data.get("data") or [])


def venue_positions_by_display(adapter: Any) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for row in fetch_live_positions(adapter):
        venue_sym = str(row.get("symbol") or "")
        display = _unify_kucoin_symbol(venue_sym, futures=True) or venue_sym
        if not bool(row.get("isOpen", True)):
            continue
        out[display] = row
    return out


def series_to_json(series: list[dict[str, Any]]) -> str:
    return json.dumps(series, separators=(",", ":"))