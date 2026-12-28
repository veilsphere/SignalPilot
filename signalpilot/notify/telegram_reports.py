"""Build Telegram status/report/digest text from sqlite (read-only)."""

from __future__ import annotations

import html
import sqlite3
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from signalpilot.emergency.engine import EmergencyEngine
from signalpilot.gui.i18n import t
from signalpilot.regime.consumer import MarketRegimeConsumer
from signalpilot.storage import db as storage

_BERLIN = ZoneInfo("Europe/Berlin")
TELEGRAM_TEXT_LIMIT = 4000
_FILTER_ONLY_SKIP = frozenset({"site_paper", "signal_inactive", "paper_or_inactive"})

# Unicode emoji for Telegram HTML. Kept in Python so all 12 locales stay consistent.
ICON_BRAND = "📡"
ICON_MODE = "📄"
ICON_MODE_LIVE = "⚡"
ICON_WORKER_ON = "🟢"
ICON_WORKER_OFF = "⚪"
ICON_GATE_OPEN = "🚪"
ICON_GATE_CLOSED = "🚫"
ICON_POSITIONS = "📌"
ICON_ORDERS = "🧾"
ICON_TIME = "🕐"
ICON_EMERGENCY = "🚨"
ICON_REGIME = "🌐"
ICON_KILL_ON = "🛑"
ICON_KILL_OFF = "🛡️"
ICON_REPORTING = "📬"
ICON_ACTIVITY = "📋"
ICON_ENTERED = "✅"
ICON_SKIPPED = "⏭️"
ICON_TARGETS = "🎯"
ICON_STOPS = "⏹️"
ICON_HEALTH = "💚"
ICON_DIGEST = "📊"
ICON_LAST = "🕒"
ICON_RECONCILE = "🔗"


def mode_icon(mode: str) -> str:
    return ICON_MODE_LIVE if (mode or "").strip().lower() == "live" else ICON_MODE


def worker_icon(running: bool) -> str:
    return ICON_WORKER_ON if running else ICON_WORKER_OFF


def gate_icon(open_gate: bool) -> str:
    return ICON_GATE_OPEN if open_gate else ICON_GATE_CLOSED


def kill_icon(killed: bool) -> str:
    return ICON_KILL_ON if killed else ICON_KILL_OFF


def icon_line(icon: str, text: str) -> str:
    return f"{icon} {text}"


def worker_state_extra(bot_running: bool, process_state: str) -> str:
    """Return process_state only when it adds information beyond on/off."""
    state = (process_state or "").strip()
    if not state:
        return ""
    norm = state.lower()
    if norm in {"unknown", ""}:
        return ""
    if bot_running and norm in {"running", "active", "on"}:
        return ""
    if not bot_running and norm in {"stopped", "inactive", "off"}:
        return ""
    return state


@dataclass(frozen=True)
class ReportBundle:
    status_text: str
    digest_text: str
    full_report_text: str


def _h(value: Any) -> str:
    return html.escape(str(value), quote=False)


def cap_telegram_message(text: str, lang: str, *, limit: int = TELEGRAM_TEXT_LIMIT) -> str:
    if len(text) <= limit:
        return text
    suffix = t("telegram_truncated", lang)
    keep = max(0, limit - len(suffix) - 1)
    return text[:keep].rstrip() + "\n" + suffix


def _day_window_berlin(day: datetime | None = None) -> tuple[str, str]:
    """Return UTC ISO bounds for a calendar day in Europe/Berlin."""
    local = (day or datetime.now(_BERLIN)).astimezone(_BERLIN)
    start_local = local.replace(hour=0, minute=0, second=0, microsecond=0)
    end_local = start_local + timedelta(days=1)
    start_utc = start_local.astimezone(UTC).isoformat()
    end_utc = end_local.astimezone(UTC).isoformat()
    return start_utc, end_utc


def _berlin_time_short() -> str:
    now = datetime.now(_BERLIN)
    zone = now.strftime("%Z") or "CET"
    return f"{now.strftime('%H:%M')} {zone}"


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
    if int(row.get("locally_closed") or 0):
        return "closed"
    status = str(row.get("site_status") or row.get("last_status") or "").lower()
    display = str(row.get("last_status") or "").lower()
    skip = (row.get("skip_reason") or "").strip()
    if skip:
        return "skipped"
    if display in ("closed", "cancelled", "expired") and status in ("open", "partial"):
        return "closed"
    if status in ("open", "partial", "queued"):
        return "entered"
    if status in ("skipped",):
        return "skipped"
    if status:
        return status
    return "unknown"


def _skip_reason_label(code: str, lang: str) -> str:
    key = f"skip_reason_{code}"
    label = t(key, lang)
    if label == key:
        label = t("skip_reason_unknown", lang)
    return label


def _entry_gate_from_conn(
    conn: sqlite3.Connection, *, bot_running: bool, killed: bool
) -> tuple[bool, str]:
    emerg_engine = EmergencyEngine(conn)
    if killed:
        return False, "killed"
    if not emerg_engine.allows_new_entries():
        from signalpilot.execution.entry_halt import halt_reason_for_gate

        return False, halt_reason_for_gate(emerg_engine)
    if not bot_running:
        return False, "worker_stopped"
    if not MarketRegimeConsumer(conn).allows_new_entries():
        return False, "regime_block"
    return True, "open"


def _entry_gate_from_ctx(ctx: dict[str, Any]) -> tuple[bool, str]:
    if ctx.get("killed"):
        return False, "killed"
    if int(ctx.get("emergency_level", 0)) >= 1:
        if str(ctx.get("emergency_reason") or "").startswith("operator_stop_all"):
            return False, "stop_all"
        return False, "emergency_l1"
    if not ctx.get("bot_running"):
        return False, "worker_stopped"
    regime = str(ctx.get("regime", "NORMAL")).upper()
    if regime in ("HIGH_RISK", "CRISIS"):
        return False, "regime_block"
    return True, "open"


def _entry_reason_text(reason: str, lang: str, *, open_gate: bool) -> str:
    if open_gate:
        return t("operator_entries_open", lang)
    if reason.startswith("emergency"):
        return t("operator_entries_reason_emergency", lang)
    mapping = {
        "killed": "operator_entries_reason_killed",
        "stop_all": "operator_entries_reason_stop_all",
        "worker_stopped": "operator_entries_reason_worker_stopped",
        "regime_block": "operator_entries_reason_regime",
        "reconcile": "operator_entries_reason_reconcile",
    }
    key = mapping.get(reason, "operator_entries_blocked")
    return t(key, lang)


def _summarize_skips(day_rows: list[dict[str, Any]], lang: str) -> tuple[list[str], set[str]]:
    """Return HTML lines for skipped summary and the set of machine reason codes."""
    codes: list[str] = []
    samples: dict[str, list[str]] = {}
    for row in day_rows:
        if _classify_signal_row(row) != "skipped":
            continue
        reason = (row.get("skip_reason") or row.get("dlq_reason") or "unknown").strip() or "unknown"
        codes.append(reason)
        sym = str(row.get("symbol") or row.get("order_symbol") or "").strip()
        if sym and len(samples.setdefault(reason, [])) < 3:
            samples[reason].append(sym)
    if not codes:
        return [], set()
    counts = Counter(codes)
    lines: list[str] = []
    for reason, count in counts.most_common():
        label = _skip_reason_label(reason, lang)
        line = t("telegram_report_skip_line", lang).format(
            count=count, label=_h(label), code=_h(reason)
        )
        sample_syms = samples.get(reason) or []
        if sample_syms:
            line += " " + t("telegram_report_skip_samples", lang).format(
                samples=_h(", ".join(sample_syms))
            )
        lines.append(f"• {line}")
    return lines, set(counts.keys())


def _snapshot_header_lines(
    *,
    lang: str,
    mode: str,
    bot_running: bool,
    process_state: str,
    entry_open: bool,
    entry_reason: str,
    open_positions: int,
    last_event: str,
) -> list[str]:
    worker = t(
        "telegram_report_worker_running" if bot_running else "telegram_report_worker_stopped",
        lang,
    )
    gate_status = (
        t("telegram_report_gate_open", lang)
        if entry_open
        else t("telegram_report_gate_closed", lang)
    )
    gate_detail = _entry_reason_text(entry_reason, lang, open_gate=entry_open)
    worker_line = t("telegram_report_worker", lang).format(worker=_h(worker))
    extra = worker_state_extra(bot_running, process_state)
    if extra:
        worker_line = f"{worker_line} ({_h(extra)})"
    gate_line = t("telegram_report_entry_gate", lang).format(status=_h(gate_status))
    if not entry_open:
        gate_line = f"{gate_line} — {_h(gate_detail)}"
    lines = [
        icon_line(ICON_BRAND, f"<b>{t('telegram_brand', lang)}</b>"),
        icon_line(mode_icon(mode), t("telegram_report_mode", lang).format(mode=_h(mode))),
        icon_line(worker_icon(bot_running), worker_line),
        icon_line(gate_icon(entry_open), gate_line),
        icon_line(
            ICON_POSITIONS, t("telegram_report_open_positions", lang).format(n=open_positions)
        ),
    ]
    if last_event:
        # last_event is already HTML-escaped by the caller.
        lines.append(
            icon_line(ICON_LAST, t("telegram_report_last_event", lang).format(event=last_event))
        )
    lines.append(
        icon_line(
            ICON_TIME, t("telegram_report_updated", lang).format(time=_h(_berlin_time_short()))
        )
    )
    return lines


def _snapshot_risk_lines(
    *,
    lang: str,
    emergency_level: int,
    regime: str,
    killed: bool,
    open_orders: int | None = None,
) -> list[str]:
    lines = [
        icon_line(
            ICON_EMERGENCY, t("telegram_report_emergency", lang).format(level=int(emergency_level))
        ),
        icon_line(ICON_REGIME, t("telegram_report_regime", lang).format(regime=_h(regime))),
    ]
    if open_orders is not None:
        lines.append(
            icon_line(ICON_ORDERS, t("telegram_report_open_orders", lang).format(n=open_orders))
        )
    lines.append(
        icon_line(
            kill_icon(killed),
            t("telegram_report_killed", lang).format(
                killed=_h(
                    t("telegram_killed_on", lang) if killed else t("telegram_killed_off", lang)
                )
            ),
        )
    )
    return lines


def format_operator_status_html(ctx: dict[str, Any], lang: str) -> str:
    """Compact operator snapshot for /status (no balance or session PnL)."""
    entry_open, entry_reason = _entry_gate_from_ctx(ctx)
    state = str(ctx.get("process_state") or ctx.get("state") or "unknown")
    lines = _snapshot_header_lines(
        lang=lang,
        mode=str(ctx.get("mode", "paper")),
        bot_running=bool(ctx.get("bot_running")),
        process_state=state,
        entry_open=entry_open,
        entry_reason=entry_reason,
        open_positions=int(ctx.get("open_positions", 0)),
        last_event="",
    )
    lines.extend(
        _snapshot_risk_lines(
            lang=lang,
            emergency_level=int(ctx.get("emergency_level", 0)),
            regime=str(ctx.get("regime", "NORMAL")),
            killed=bool(ctx.get("killed")),
        )
    )
    return "\n".join(lines)


def format_operator_health_html(ctx: dict[str, Any], lang: str) -> str:
    reconciled = ctx.get("reconciled", True)
    rec = t("telegram_bool_yes", lang) if reconciled else t("telegram_bool_no", lang)
    killed = bool(ctx.get("killed"))
    kill = t("telegram_killed_on", lang) if killed else t("telegram_killed_off", lang)
    return "\n".join(
        [
            icon_line(ICON_HEALTH, f"<b>{t('telegram_health_title', lang)}</b>"),
            icon_line(
                ICON_REGIME,
                t("telegram_health_regime", lang).format(regime=_h(ctx.get("regime", "NORMAL"))),
            ),
            icon_line(
                ICON_RECONCILE, t("telegram_health_reconciled", lang).format(reconciled=_h(rec))
            ),
            icon_line(kill_icon(killed), t("telegram_health_killed", lang).format(killed=_h(kill))),
        ]
    )


def format_operator_positions_html(ctx: dict[str, Any], lang: str) -> str:
    positions = list(ctx.get("positions") or [])
    n = int(ctx.get("open_positions", 0) or len(positions))
    lines = [
        icon_line(ICON_POSITIONS, f"<b>{t('telegram_positions_title', lang)}</b>"),
        t("telegram_positions_count", lang).format(n=n),
    ]
    for pos in positions[:20]:
        sid = _h(pos.get("signal_id") or "?")
        symbol = _h(pos.get("symbol") or "—")
        side = _h(pos.get("side") or "—")
        qty = pos.get("qty")
        qty_s = _h(qty) if qty is not None else "—"
        lines.append(f"• <code>{sid}</code> {symbol} {side} qty={qty_s}")
    if n > 20:
        lines.append(t("telegram_positions_more", lang).format(n=n - 20))
    if n == 0:
        lines.append(t("telegram_close_empty", lang))
    return "\n".join(lines)


def format_welcome_html(ctx: dict[str, Any], lang: str, *, reporting_enabled: bool) -> str:
    snapshot = format_operator_status_html(ctx, lang)
    reporting = t(
        "telegram_digest_worker_on" if reporting_enabled else "telegram_digest_worker_off", lang
    )
    report_line = icon_line(
        ICON_REPORTING,
        t("telegram_welcome_reporting", lang).format(reporting=_h(reporting)),
    )
    intro = t("telegram_welcome_intro", lang)
    hint = t("telegram_welcome_use_buttons", lang)
    return "\n".join([snapshot, report_line, "", intro, hint])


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
        r for r in feed if r.get("last_seen_at") and start_utc <= str(r["last_seen_at"]) < end_utc
    ]
    if not day_rows and for_digest:
        cur = conn.execute(
            """
            SELECT id, last_status, site_status, locally_closed, skip_reason,
                   symbol, side, last_seen_at
            FROM processed_signals
            WHERE last_seen_at >= ? AND last_seen_at < ?
            ORDER BY last_seen_at DESC
            """,
            (start_utc, end_utc),
        )
        day_rows = [dict(row) for row in cur.fetchall()]

    entered: list[str] = []
    for row in day_rows:
        if _classify_signal_row(row) != "entered":
            continue
        sid = str(row.get("signal_id") or row.get("id") or "?")
        sym = row.get("symbol") or row.get("order_symbol") or "?"
        entered.append(f"• {_h(sid)} {_h(sym)}")

    skip_lines, skip_codes = _summarize_skips(day_rows, lang)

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
            targets.append(f"• {_h(eid)}: {_h(detail or t('telegram_report_partial_close', lang))}")
        if et == "position" and to_s == "CLOSED":
            if detail:
                stops.append(f"• {_h(eid)}: {_h(detail)}")
            else:
                stops.append(f"• {_h(eid)}")
        if et == "regime":
            regime_lines.append(f"• {_h(to_s)}" + (f" ({_h(detail)})" if detail else ""))
        if et == "emergency":
            emerg_lines.append(f"• {_h(to_s)}" + (f" ({_h(detail)})" if detail else ""))

    last_event = ""
    if feed:
        top = feed[0]
        kind = _classify_signal_row(top)
        sid = top.get("signal_id") or top.get("id") or ""
        sym = top.get("symbol") or ""
        if kind == "skipped":
            reason = (top.get("skip_reason") or "").strip()
            if reason:
                label = _skip_reason_label(reason, lang)
                last_event = t("telegram_last_skip", lang).format(
                    symbol=_h(sym), reason=_h(label), code=_h(reason)
                )
            else:
                last_event = f"{_h(sid)} {_h(sym)}"
        else:
            last_event = f"{_h(sid)} {_h(sym)} {_h(top.get('last_status') or '')}".strip()

    entry_open, entry_reason = _entry_gate_from_conn(
        conn, bot_running=bot_running, killed=risk.killed
    )
    header = _snapshot_header_lines(
        lang=lang,
        mode=mode,
        bot_running=bot_running,
        process_state=process_state,
        entry_open=entry_open,
        entry_reason=entry_reason,
        open_positions=len(positions),
        last_event=last_event,
    )
    header.extend(
        _snapshot_risk_lines(
            lang=lang,
            emergency_level=int(emerg.level),
            regime=str(regime.state),
            killed=bool(risk.killed),
            open_orders=len(orders),
        )
    )

    skipped_n = sum(1 for row in day_rows if _classify_signal_row(row) == "skipped")

    local_date = (day or datetime.now(_BERLIN)).astimezone(_BERLIN).strftime("%Y-%m-%d")
    none = t("telegram_report_none", lang)
    report_sections = [
        *header,
        "",
        icon_line(
            ICON_ACTIVITY,
            f"<b>{t('telegram_report_heading_activity', lang).format(date=_h(local_date))}</b>",
        ),
        icon_line(ICON_ENTERED, t("telegram_report_entered", lang).format(n=len(entered))),
        *(entered or [none]),
        "",
        icon_line(ICON_SKIPPED, t("telegram_report_skipped", lang).format(n=skipped_n)),
        *(skip_lines or [none]),
    ]
    if entry_open and skip_codes and skip_codes <= _FILTER_ONLY_SKIP:
        report_sections.append("")
        report_sections.append(t("operator_entries_open_but_filtered", lang))

    report_sections.extend(
        [
            "",
            icon_line(ICON_TARGETS, t("telegram_report_targets", lang).format(n=len(targets))),
            *(_collapse_consecutive_lines(targets) or [none]),
            "",
            icon_line(ICON_STOPS, t("telegram_report_stops", lang).format(n=len(stops))),
            *(_collapse_consecutive_lines(stops) or [none]),
        ]
    )
    regime_lines = _collapse_consecutive_lines(regime_lines)
    emerg_lines = _collapse_consecutive_lines(emerg_lines)
    if regime_lines:
        report_sections.extend(
            [
                "",
                icon_line(ICON_REGIME, f"<b>{t('telegram_report_heading_regime', lang)}</b>"),
                *regime_lines,
            ]
        )
    if emerg_lines:
        report_sections.extend(
            [
                "",
                icon_line(ICON_EMERGENCY, f"<b>{t('telegram_report_heading_emergency', lang)}</b>"),
                *emerg_lines,
            ]
        )

    worker_short = t(
        "telegram_digest_worker_on" if bot_running else "telegram_digest_worker_off", lang
    )
    digest_lines = [
        icon_line(
            ICON_DIGEST, f"<b>{t('telegram_digest_title', lang).format(date=_h(local_date))}</b>"
        ),
        icon_line(
            mode_icon(mode),
            t("telegram_digest_mode_worker", lang).format(mode=_h(mode), worker=_h(worker_short)),
        ),
        icon_line(
            ICON_ENTERED,
            t("telegram_digest_counts", lang).format(entered=len(entered), skipped=skipped_n),
        ),
    ]
    if skip_lines:
        digest_lines.append(
            icon_line(
                ICON_SKIPPED,
                t("telegram_digest_skips_summary", lang).format(
                    summary=_h("; ".join(line.lstrip("• ") for line in skip_lines[:4]))
                ),
            )
        )
    digest_lines.extend(
        [
            icon_line(ICON_POSITIONS, t("telegram_digest_open", lang).format(n=len(positions))),
            icon_line(
                ICON_TARGETS,
                t("telegram_digest_exits", lang).format(targets=len(targets), stops=len(stops)),
            ),
        ]
    )
    if entry_open and skip_codes and skip_codes <= _FILTER_ONLY_SKIP:
        digest_lines.append(t("operator_entries_open_but_filtered", lang))
    if not entered and not skip_lines and not targets and not stops:
        digest_lines.append(t("telegram_digest_empty_day", lang))

    status_text = "\n".join(header)
    digest_text = cap_telegram_message("\n".join(digest_lines), lang)
    full_report_text = cap_telegram_message("\n".join(report_sections), lang)

    return ReportBundle(
        status_text=status_text,
        digest_text=digest_text,
        full_report_text=full_report_text,
    )
