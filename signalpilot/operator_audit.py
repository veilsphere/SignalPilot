"""Operator audit log: durable events the admin can read on /system/audit."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from signalpilot.logging_setup import redact_text
from signalpilot.storage import db as storage

BERLIN = ZoneInfo("Europe/Berlin")

CATEGORIES = ("errors", "changes", "trading", "telegram", "auth", "system")
PAGE_SIZE = 50

# Map historical risk_audit.action values when category was not stored.
_ACTION_CATEGORY: dict[str, str] = {
    "risk_config": "system",
    "execution_start": "system",
    "emergency_trigger": "changes",
    "emergency_clear": "changes",
    "emergency_l2_cancel": "changes",
    "emergency_l2_cancel_failed": "errors",
    "l3_reduce_skipped": "changes",
    "startup_reconcile": "system",
    "reconcile_complete": "system",
    "unknown_cleared": "trading",
    "crash_recovery_adopt": "system",
    "move_stop": "trading",
    "manual_sl_removed": "trading",
    "funding_estimate_error": "errors",
    "login_ok": "auth",
    "login_fail": "auth",
    "logout": "auth",
    "worker_start": "system",
    "worker_start_failed": "errors",
    "worker_stop": "system",
    "worker_stop_failed": "errors",
    "worker_kill": "changes",
    "pause_l1": "changes",
    "resume_l1": "changes",
    "entry_gate": "changes",
    "config_change": "changes",
    "telegram_command": "telegram",
    "signal_entered": "trading",
    "signal_skipped": "trading",
    "order_place": "trading",
    "order_place_failed": "errors",
    "order_cancel": "trading",
    "order_cancel_failed": "errors",
    "order_close": "trading",
    "order_close_failed": "errors",
    "order_rejected": "errors",
    "order_skipped": "trading",
    "exchange_error": "errors",
    "http_error": "errors",
    "app_error": "errors",
    "regime_change": "system",
    "gui_start": "system",
}

_ENTRY_GATE_ACTION = "entry_gate"


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def format_berlin(iso_ts: str | None) -> str:
    """Format a stored UTC timestamp for the operator (Europe/Berlin)."""
    if not iso_ts:
        return "—"
    try:
        dt = datetime.fromisoformat(str(iso_ts).replace("Z", "+00:00"))
    except ValueError:
        return str(iso_ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(BERLIN).strftime("%Y-%m-%d %H:%M:%S %Z")


def infer_category(action: str | None) -> str:
    raw = str(action or "")
    if raw in _ACTION_CATEGORY:
        return _ACTION_CATEGORY[raw]
    if raw.startswith("signal_action:"):
        return "trading"
    if "error" in raw.lower() or "fail" in raw.lower() or "reject" in raw.lower():
        return "errors"
    if raw.startswith("emergency") or raw.endswith("_clear"):
        return "changes"
    return "system"


def _clean_detail(detail: str | None) -> str | None:
    if detail is None:
        return None
    text = redact_text(str(detail)).strip()
    if len(text) > 2000:
        text = text[:2000] + "…"
    return text or None


def append_operator_audit(
    conn: sqlite3.Connection,
    *,
    action: str,
    category: str | None = None,
    actor: str | None = None,
    source: str | None = None,
    detail: str | None = None,
    reason: str | None = None,
    config_version: int | None = None,
) -> None:
    """Persist one operator-visible event. Never stores secrets in the clear."""
    storage.init_schema(conn)
    cat = category or infer_category(action)
    if cat not in CATEGORIES:
        cat = "system"
    parts: list[str] = []
    cleaned = _clean_detail(detail)
    if cleaned:
        parts.append(cleaned)
    if reason:
        parts.append(f"reason={redact_text(str(reason))}")
    if actor:
        parts.append(f"actor={redact_text(str(actor))}")
    if source:
        parts.append(f"source={redact_text(str(source))}")
    detail_text = " | ".join(parts) if parts else None
    conn.execute(
        """
        INSERT INTO risk_audit (action, detail, config_version, created_at, category, actor, source)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            action,
            detail_text,
            config_version,
            _utc_now(),
            cat,
            redact_text(actor) if actor else None,
            redact_text(source) if source else None,
        ),
    )
    conn.commit()


def _category_filter_sql(category: str | None) -> tuple[str, list[Any]]:
    if not category or category not in CATEGORIES:
        return "", []
    mapped = [action for action, cat in _ACTION_CATEGORY.items() if cat == category]
    clauses = ["category = ?"]
    params: list[Any] = [category]
    if mapped:
        marks = ",".join("?" for _ in mapped)
        clauses.append(f"(category IS NULL AND action IN ({marks}))")
        params.extend(mapped)
    if category == "trading":
        clauses.append("(category IS NULL AND action LIKE 'signal_action:%')")
    if category == "errors":
        clauses.append(
            "(category IS NULL AND (action LIKE '%error%' OR action LIKE '%fail%' "
            "OR action LIKE '%reject%'))"
        )
    return "WHERE " + " OR ".join(clauses), params


def list_operator_audit(
    conn: sqlite3.Connection,
    *,
    category: str | None = None,
    page: int = 1,
    page_size: int = PAGE_SIZE,
) -> tuple[list[dict[str, Any]], int]:
    """Return newest-first rows plus the total matching count."""
    storage.init_schema(conn)
    page = max(1, int(page))
    page_size = max(1, min(200, int(page_size)))
    where, params = _category_filter_sql(category)
    total = int(conn.execute(f"SELECT COUNT(*) FROM risk_audit {where}", params).fetchone()[0])
    offset = (page - 1) * page_size
    rows = conn.execute(
        f"""
        SELECT id, action, detail, config_version, created_at, category, actor, source
        FROM risk_audit
        {where}
        ORDER BY id DESC
        LIMIT ? OFFSET ?
        """,
        [*params, page_size, offset],
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["category"] = item.get("category") or infer_category(item.get("action"))
        item["created_at_berlin"] = format_berlin(item.get("created_at"))
        out.append(item)
    return out, total


def last_entry_gate(conn: sqlite3.Connection) -> dict[str, Any] | None:
    storage.init_schema(conn)
    row = conn.execute(
        "SELECT action, detail, created_at, actor, source FROM risk_audit "
        "WHERE action = ? ORDER BY id DESC LIMIT 1",
        (_ENTRY_GATE_ACTION,),
    ).fetchone()
    return dict(row) if row else None


def record_entry_gate_if_changed(
    conn: sqlite3.Connection,
    *,
    open: bool,
    reason: str,
    actor: str = "system",
    source: str = "dashboard",
) -> bool:
    """Write an audit row when the entry gate opens or closes. Returns True if written."""
    state = "open" if open else "closed"
    detail = f"{state}:{reason}"
    prev = last_entry_gate(conn)
    if prev is not None:
        prev_detail = str(prev.get("detail") or "")
        # detail may have been expanded with actor/source suffixes.
        if prev_detail.startswith(detail) or detail in prev_detail.split(" | ", 1)[0]:
            return False
    append_operator_audit(
        conn,
        action=_ENTRY_GATE_ACTION,
        category="changes",
        actor=actor,
        source=source,
        detail=detail,
        reason=reason,
    )
    return True


def encode_json(payload: dict[str, Any]) -> str:
    return redact_text(json.dumps(payload, ensure_ascii=False, default=str))
