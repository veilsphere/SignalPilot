"""Build Telegram status/report/digest text from sqlite (read-only)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from signalpilot.storage import db as storage

_BERLIN = ZoneInfo("Europe/Berlin")


@dataclass(frozen=True)
class ReportBundle:
    status_text: str
    digest_text: str
    full_report_text: str


def _day_window_berlin(day: datetime | None = None) -> tuple[str, str]:
    """Return UTC ISO bounds for a calendar day in Europe/Berlin."""
    local = (day or datetime.now(_BERLIN)).astimezone(_BERLIN)
    start_local = local.replace(hour=0, minute=0, second=0, microsecond=0)
    end_local = start_local + timedelta(days=1)
    start_utc = start_local.astimezone(UTC).isoformat()
    end_utc = end_local.astimezone(UTC).isoformat()
    return start_utc, end_utc


def _fetch_transitions_since(conn: sqlite3.Connection, since_iso: str) -> list[dict[str, Any]]:
    cur = conn.execute(
        """
        SELECT entity_type, entity_id, from_state, to_state, detail, created_at
        FROM state_transitions
        WHERE created_at >= ?
        ORDER BY id ASC
        """,
        (since_iso,),
    )
    return [dict(row) for row in cur.fetchall()]


def _classify_signal_row(row: dict[str, Any]) -> str:
    status = str(row.get("last_status") or "").lower()
    skip = (row.get("skip_reason") or "").strip()
    if skip:
        return "skipped"
    if status in ("open", "partial", "queued"):
        return "entered"
    if status in ("skipped",):
        return "skipped"
    if status:
        return status
    return "unknown"


def build_report_bundle(
    conn: sqlite3.Connection,
    *,
    mode: str,
    bot_running: bool,
    process_state: str,
    for_digest: bool = False,
    day: datetime | None = None,
) -> ReportBundle:
    storage.init_schema(conn)
    risk = storage.load_risk_state(conn)
    emerg = storage.load_emergency(conn)
    regime = storage.load_market_regime(conn)
    positions = storage.list_open_positions(conn)
    orders = storage.list_open_orders(conn)
    feed = storage.fetch_signal_feed_rows(conn, limit=100)
    start_utc, end_utc = _day_window_berlin(day)

    day_rows = [
        r
        for r in feed
        if r.get("last_seen_at") and start_utc <= str(r["last_seen_at"]) < end_utc
    ]
    if not day_rows and for_digest:
        cur = conn.execute(
            """
            SELECT id, last_status, skip_reason, symbol, side, last_seen_at
            FROM processed_signals
            WHERE last_seen_at >= ? AND last_seen_at < ?
            ORDER BY last_seen_at DESC
            """,
            (start_utc, end_utc),
        )
        day_rows = [dict(row) for row in cur.fetchall()]

    entered: list[str] = []
    skipped: list[str] = []
    for row in day_rows:
        kind = _classify_signal_row(row)
        sid = str(row.get("signal_id") or row.get("id") or "?")
        sym = row.get("symbol") or row.get("order_symbol") or "?"
        if kind == "skipped":
            reason = (row.get("skip_reason") or row.get("dlq_reason") or "—").strip()
            skipped.append(f"• {sid} {sym}: {reason}")
        elif kind == "entered":
            entered.append(f"• {sid} {sym}")

    transitions = _fetch_transitions_since(conn, start_utc)
    targets: list[str] = []
    stops: list[str] = []
    regime_lines: list[str] = []
    emerg_lines: list[str] = []
    for tr in transitions:
        et = str(tr.get("entity_type") or "")
        to_s = str(tr.get("to_state") or "")
        detail = (tr.get("detail") or "").strip()
        eid = str(tr.get("entity_id") or "")
        if et == "position" and to_s == "PARTIALLY_CLOSED":
            if detail:
                targets.append(f"• {eid}: {detail}")
            else:
                targets.append(f"• {eid}: partial close")
        if et == "position" and to_s == "CLOSED":
            if detail and ("stop" in detail.lower() or "sl" in detail.lower()):
                stops.append(f"• {eid}: {detail}")
            elif detail:
                stops.append(f"• {eid}: {detail}")
        if et == "regime":
            regime_lines.append(f"• {to_s}" + (f" ({detail})" if detail else ""))
        if et == "emergency":
            emerg_lines.append(f"• {to_s}" + (f" ({detail})" if detail else ""))

    last_signal = ""
    if feed:
        top = feed[0]
        last_signal = (
            f"{top.get('signal_id') or top.get('id')} "
            f"{top.get('symbol') or ''} {top.get('last_status') or ''}".strip()
        )

    local_date = (day or datetime.now(_BERLIN)).astimezone(_BERLIN).strftime("%Y-%m-%d")
    status_lines = [
        f"mode: {mode}",
        f"worker: {'running' if bot_running else 'stopped'} ({process_state})",
        f"emergency: L{int(emerg.level)}",
        f"regime: {regime.state}",
        f"open positions: {len(positions)}",
        f"open orders: {len(orders)}",
        f"killed: {risk.killed}",
    ]
    if last_signal:
        status_lines.append(f"last signal: {last_signal}")

    report_sections = [
        "— Status —",
        *status_lines,
        "",
        f"— Activity ({local_date}) —",
        f"entered ({len(entered)}):",
        *(entered or ["(none)"]),
        "",
        f"skipped ({len(skipped)}):",
        *(skipped or ["(none)"]),
        "",
        f"targets / partial ({len(targets)}):",
        *(targets or ["(none)"]),
        "",
        f"stops / closes ({len(stops)}):",
        *(stops or ["(none)"]),
    ]
    if regime_lines:
        report_sections.extend(["", "— Regime —", *regime_lines])
    if emerg_lines:
        report_sections.extend(["", "— Emergency —", *emerg_lines])

    digest_lines = [
        f"Daily digest ({local_date})",
        f"mode {mode} · worker {'on' if bot_running else 'off'}",
        f"entered: {len(entered)} · skipped: {len(skipped)}",
        f"open positions: {len(positions)}",
        f"targets/partials: {len(targets)} · stops/closes: {len(stops)}",
    ]
    if not entered and not skipped and not targets and not stops:
        digest_lines.append("No signal activity recorded for this day.")

    return ReportBundle(
        status_text="\n".join(status_lines),
        digest_text="\n".join(digest_lines),
        full_report_text="\n".join(report_sections),
    )