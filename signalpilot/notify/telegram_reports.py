"""Build Telegram status/report/digest text from sqlite (read-only)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from signalpilot.gui.i18n import t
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


def _collapse_consecutive_lines(lines: list[str]) -> list[str]:
    if not lines:
        return []
    out: list[str] = []
    prev: str | None = None
    count = 0
    for line in lines:
        if line == prev:
            count += 1
            continue
        if prev is not None:
            out.append(f"{prev} × {count}" if count > 1 else prev)
        prev = line
        count = 1
    if prev is not None:
        out.append(f"{prev} × {count}" if count > 1 else prev)
    return out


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
    lang: str = "en",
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
            targets.append(
                f"• {eid}: {detail or t('telegram_report_partial_close', lang)}"
            )
        if et == "position" and to_s == "CLOSED":
            if detail:
                stops.append(f"• {eid}: {detail}")
            else:
                stops.append(f"• {eid}")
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
    worker = t(
        "telegram_report_worker_running" if bot_running else "telegram_report_worker_stopped",
        lang,
    )
    none = t("telegram_report_none", lang)
    status_lines = [
        t("telegram_report_mode", lang).format(mode=mode),
        t("telegram_report_worker", lang).format(worker=worker, state=process_state),
        t("telegram_report_emergency", lang).format(level=int(emerg.level)),
        t("telegram_report_regime", lang).format(regime=regime.state),
        t("telegram_report_open_positions", lang).format(n=len(positions)),
        t("telegram_report_open_orders", lang).format(n=len(orders)),
        t("telegram_report_killed", lang).format(killed=risk.killed),
    ]
    if last_signal:
        status_lines.append(t("telegram_report_last_signal", lang).format(signal=last_signal))

    report_sections = [
        t("telegram_report_heading_status", lang),
        *status_lines,
        "",
        t("telegram_report_heading_activity", lang).format(date=local_date),
        t("telegram_report_entered", lang).format(n=len(entered)),
        *(entered or [none]),
        "",
        t("telegram_report_skipped", lang).format(n=len(skipped)),
        *(skipped or [none]),
        "",
        t("telegram_report_targets", lang).format(n=len(targets)),
        *(targets or [none]),
        "",
        t("telegram_report_stops", lang).format(n=len(stops)),
        *(stops or [none]),
    ]
    regime_lines = _collapse_consecutive_lines(regime_lines)
    emerg_lines = _collapse_consecutive_lines(emerg_lines)
    if regime_lines:
        report_sections.extend(["", t("telegram_report_heading_regime", lang), *regime_lines])
    if emerg_lines:
        report_sections.extend(["", t("telegram_report_heading_emergency", lang), *emerg_lines])

    worker_short = t("telegram_digest_worker_on" if bot_running else "telegram_digest_worker_off", lang)
    digest_lines = [
        t("telegram_digest_title", lang).format(date=local_date),
        t("telegram_digest_mode_worker", lang).format(mode=mode, worker=worker_short),
        t("telegram_digest_counts", lang).format(entered=len(entered), skipped=len(skipped)),
        t("telegram_digest_open", lang).format(n=len(positions)),
        t("telegram_digest_exits", lang).format(targets=len(targets), stops=len(stops)),
    ]
    if not entered and not skipped and not targets and not stops:
        digest_lines.append(t("telegram_digest_empty_day", lang))

    return ReportBundle(
        status_text="\n".join(status_lines),
        digest_text="\n".join(digest_lines),
        full_report_text="\n".join(report_sections),
    )
