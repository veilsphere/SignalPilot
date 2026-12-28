"""Evidence-based Troubleshooting Center diagnostics for SignalPilot Atlas."""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone
from typing import Any

from signalpilot.config import AppConfig
from signalpilot.gui.botctl import BotStatus
from signalpilot.gui.operator_context import operator_glance
from signalpilot.gui.risk_ux import header_indicators
from signalpilot.storage import db as storage

# All 15 required diagnostic condition codes in deterministic display order.
DIAGNOSTIC_CODES: tuple[str, ...] = (
    "worker_stopped",
    "invalid_api_key",
    "exchange_disconnected",
    "no_signals_from_mtb",
    "signal_expired",
    "insufficient_balance",
    "order_rejected_by_exchange",
    "unsupported_symbol",
    "risk_settings_blocked",
    "guardian_blocked",
    "paper_mode_active",
    "live_account_disabled",
    "api_rate_limit_hit",
    "account_state_not_synced",
    "unknown_insufficient_data",
)

_SECRET_RE = re.compile(
    r"(?i)(api[_-]?key|secret|passphrase|token|authorization|bearer)\s*[:=]\s*[^\s,;\"']+"
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _redact(text: str | None, max_len: int = 160) -> str:
    if not text:
        return ""
    cleaned = _SECRET_RE.sub(r"\1=[REDACTED]", str(text)).strip()
    if len(cleaned) > max_len:
        return cleaned[: max_len - 1] + "…"
    return cleaned


def _safe_query(
    conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()
) -> list[sqlite3.Row]:
    try:
        cur = conn.execute(sql, params)
        return list(cur.fetchall())
    except sqlite3.Error:
        return []


def _safe_scalar(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> Any:
    rows = _safe_query(conn, sql, params)
    if not rows:
        return None
    return rows[0][0]


def _collect_text_evidence(conn: sqlite3.Connection, limit: int = 100) -> list[tuple[str, str]]:
    """Return recent (source, text) tuples from SQLite operational tables."""
    items: list[tuple[str, str]] = []
    for row in _safe_query(
        conn,
        "SELECT last_status, skip_reason, local_close_reason "
        "FROM processed_signals ORDER BY rowid DESC LIMIT ?",
        (limit,),
    ):
        txt = " ".join(str(x) for x in row if x).strip()
        if txt:
            items.append(("sqlite:processed_signals", txt))
    for row in _safe_query(
        conn,
        "SELECT action, detail FROM risk_audit ORDER BY rowid DESC LIMIT ?",
        (limit,),
    ):
        txt = " ".join(str(x) for x in row if x).strip()
        if txt:
            items.append(("sqlite:risk_audit", txt))
    for row in _safe_query(
        conn,
        "SELECT status, leg FROM orders ORDER BY rowid DESC LIMIT ?",
        (limit,),
    ):
        txt = " ".join(str(x) for x in row if x).strip()
        if txt:
            items.append(("sqlite:orders", txt))
    for row in _safe_query(
        conn,
        "SELECT error_reason FROM signal_dlq ORDER BY rowid DESC LIMIT ?",
        (limit,),
    ):
        if row[0]:
            items.append(("sqlite:signal_dlq", str(row[0])))
    for row in _safe_query(
        conn,
        "SELECT event_type, last_error FROM mtb_feedback_outbox ORDER BY rowid DESC LIMIT ?",
        (limit,),
    ):
        txt = " ".join(str(x) for x in row if x).strip()
        if txt:
            items.append(("sqlite:mtb_feedback_outbox", txt))
    return items


def _match_evidence(
    evidence: list[tuple[str, str]],
    pattern: re.Pattern[str],
) -> tuple[int, str, str]:
    count = 0
    first_src = ""
    first_msg = ""
    for src, txt in evidence:
        if pattern.search(txt):
            count += 1
            if not first_src:
                first_src = src
                first_msg = _redact(txt)
    return count, first_src, first_msg


def _item(
    *,
    code: str,
    status: str,
    severity: str,
    as_of: str,
    evidence_source: str,
    evidence_count: int | None,
    evidence_detail: str,
) -> dict[str, Any]:
    return {
        "code": code,
        "status": status,
        "severity": severity,
        "as_of": as_of,
        "evidence_source": evidence_source,
        "evidence_count": evidence_count,
        "evidence_detail": _redact(evidence_detail),
        "title_key": f"ts_item_{code}_title",
        "explanation_key": f"ts_item_{code}_explain",
        "action_key": f"ts_item_{code}_action",
    }


def build_troubleshooting_report(
    conn: sqlite3.Connection,
    *,
    cfg: AppConfig,
    bot: BotStatus,
    live_armed: bool = False,
) -> dict[str, Any]:
    """Build an evidence-based diagnostic report covering all 15 conditions."""
    as_of = _utc_now_iso()
    risk = storage.load_risk_state(conn)
    glance = operator_glance(conn, cfg=cfg, bot=bot, killed=risk.killed)
    ind = header_indicators(conn=conn, cfg=cfg, bot=bot, glance=glance)
    evidence = _collect_text_evidence(conn, limit=120)

    mode = str(cfg.mode.value if hasattr(cfg.mode, "value") else cfg.mode).lower()
    exchange_name = str(getattr(cfg.exchange, "name", "unknown") or "unknown")
    account_scope = str(ind.get("account_scope") or f"{exchange_name}:{mode}")

    total_signals = int(_safe_scalar(conn, "SELECT COUNT(*) FROM processed_signals") or 0)
    total_orders = int(_safe_scalar(conn, "SELECT COUNT(*) FROM orders") or 0)
    meta_rows = _safe_query(conn, "SELECT key, value FROM meta")
    meta_map = {str(r[0]): str(r[1]) for r in meta_rows if r[0] is not None}

    items: list[dict[str, Any]] = []

    # 1. Worker stopped
    if not bot.running:
        items.append(
            _item(
                code="worker_stopped",
                status="detected",
                severity="critical",
                as_of=as_of,
                evidence_source="bot_controller",
                evidence_count=1,
                evidence_detail=f"running=false pid={bot.pid or 'none'}",
            )
        )
    else:
        items.append(
            _item(
                code="worker_stopped",
                status="ok",
                severity="ok",
                as_of=as_of,
                evidence_source="bot_controller",
                evidence_count=0,
                evidence_detail=f"running=true pid={bot.pid}",
            )
        )

    # 2. Invalid API key
    auth_pat = re.compile(
        r"(invalid[_\s-]?api|api[_\s-]?key|unauthorized|authentication"
        r"|401|403|invalid signature|passphrase)",
        re.IGNORECASE,
    )
    cnt, src, msg = _match_evidence(evidence, auth_pat)
    if cnt > 0:
        items.append(
            _item(
                code="invalid_api_key",
                status="detected",
                severity="critical",
                as_of=as_of,
                evidence_source=src,
                evidence_count=cnt,
                evidence_detail=msg,
            )
        )
    else:
        has_activity = total_orders > 0 or total_signals > 0
        items.append(
            _item(
                code="invalid_api_key",
                status="ok" if has_activity else "unknown",
                severity="ok" if has_activity else "info",
                as_of=as_of,
                evidence_source="sqlite:orders,risk_audit",
                evidence_count=0,
                evidence_detail="no recent auth errors recorded",
            )
        )

    # 3. Exchange disconnected
    conn_pat = re.compile(
        r"(exchange.*disconnect|connection.*(refused|reset|error|lost)"
        r"|network[_\s-]?error|timed?\s*out|502|503|504)",
        re.IGNORECASE,
    )
    cnt, src, msg = _match_evidence(evidence, conn_pat)
    reconcile_state = str(ind.get("reconcile_state") or "unknown").lower()
    if cnt > 0 or reconcile_state in ("degraded", "error", "disconnected"):
        items.append(
            _item(
                code="exchange_disconnected",
                status="detected",
                severity="high",
                as_of=as_of,
                evidence_source=src or "header_indicators:reconcile_state",
                evidence_count=cnt or 1,
                evidence_detail=msg or f"reconcile_state={reconcile_state}",
            )
        )
    else:
        items.append(
            _item(
                code="exchange_disconnected",
                status="ok" if reconcile_state == "healthy" else "unknown",
                severity="ok" if reconcile_state == "healthy" else "info",
                as_of=as_of,
                evidence_source="header_indicators:reconcile_state",
                evidence_count=0,
                evidence_detail=f"reconcile_state={reconcile_state}",
            )
        )

    # 4. No signals from MyTraderBot
    feed_state = str(ind.get("signal_feed_state") or "unknown").lower()
    if total_signals == 0 or feed_state in ("stale", "degraded", "error"):
        items.append(
            _item(
                code="no_signals_from_mtb",
                status="detected",
                severity="medium" if total_signals == 0 else "high",
                as_of=as_of,
                evidence_source="sqlite:processed_signals,header_indicators",
                evidence_count=total_signals,
                evidence_detail=(
                    f"processed_signals={total_signals} signal_feed_state={feed_state}"
                ),
            )
        )
    else:
        items.append(
            _item(
                code="no_signals_from_mtb",
                status="ok" if feed_state == "healthy" else "unknown",
                severity="ok" if feed_state == "healthy" else "info",
                as_of=as_of,
                evidence_source="sqlite:processed_signals",
                evidence_count=total_signals,
                evidence_detail=(
                    f"processed_signals={total_signals} signal_feed_state={feed_state}"
                ),
            )
        )

    # 5. Signal expired
    exp_pat = re.compile(r"(entry_expired|signal_expired|expired|ttl)", re.IGNORECASE)
    cnt, src, msg = _match_evidence(evidence, exp_pat)
    items.append(
        _item(
            code="signal_expired",
            status="detected" if cnt > 0 else "ok",
            severity="medium" if cnt > 0 else "ok",
            as_of=as_of,
            evidence_source=src or "sqlite:processed_signals",
            evidence_count=cnt,
            evidence_detail=msg or "no expired entry signals in recent window",
        )
    )

    # 6. Insufficient balance
    bal_pat = re.compile(
        r"(insufficient[_\s-]?(balance|funds|margin)|not enough"
        r"|balance too low|margin insufficient)",
        re.IGNORECASE,
    )
    cnt, src, msg = _match_evidence(evidence, bal_pat)
    items.append(
        _item(
            code="insufficient_balance",
            status="detected" if cnt > 0 else "ok",
            severity="high" if cnt > 0 else "ok",
            as_of=as_of,
            evidence_source=src or "sqlite:orders,risk_audit",
            evidence_count=cnt,
            evidence_detail=msg or "no insufficient-balance events recorded",
        )
    )

    # 7. Order rejected by exchange
    rej_count = int(
        _safe_scalar(
            conn,
            "SELECT COUNT(*) FROM orders "
            "WHERE lower(coalesce(status,'')) IN ('rejected','failed','error')",
        )
        or 0
    )
    rej_pat = re.compile(r"(order[_\s-]?rejected|exchange[_\s-]?reject|rejected)", re.IGNORECASE)
    cnt, src, msg = _match_evidence(evidence, rej_pat)
    total_rej = max(rej_count, cnt)
    items.append(
        _item(
            code="order_rejected_by_exchange",
            status="detected" if total_rej > 0 else "ok",
            severity="high" if total_rej > 0 else "ok",
            as_of=as_of,
            evidence_source="sqlite:orders" if rej_count > 0 else (src or "sqlite:orders"),
            evidence_count=total_rej,
            evidence_detail=msg or f"rejected_orders={rej_count}",
        )
    )

    # 8. Unsupported symbol
    sym_pat = re.compile(
        r"(unsupported[_\s-]?symbol|unknown[_\s-]?symbol"
        r"|symbol[_\s-]?(not[_\s-]?found|denied|blocked|blacklisted)|market[_\s-]?not[_\s-]?found)",
        re.IGNORECASE,
    )
    cnt, src, msg = _match_evidence(evidence, sym_pat)
    items.append(
        _item(
            code="unsupported_symbol",
            status="detected" if cnt > 0 else "ok",
            severity="medium" if cnt > 0 else "ok",
            as_of=as_of,
            evidence_source=src or "sqlite:processed_signals,risk_audit",
            evidence_count=cnt,
            evidence_detail=msg or "no unsupported-symbol rejections recorded",
        )
    )

    # 9. Risk settings blocked execution
    risk_pat = re.compile(
        r"(portfolio_cap|max_open_positions|max_daily_loss|drawdown"
        r"|risk_cap|risk_blocked|exposure_limit|leverage_cap)",
        re.IGNORECASE,
    )
    cnt, src, msg = _match_evidence(evidence, risk_pat)
    items.append(
        _item(
            code="risk_settings_blocked",
            status="detected" if cnt > 0 else "ok",
            severity="medium" if cnt > 0 else "ok",
            as_of=as_of,
            evidence_source=src or "sqlite:risk_audit",
            evidence_count=cnt,
            evidence_detail=msg or "no recent risk-limit blocks recorded",
        )
    )

    # 10. Guardian blocked order
    guard_pat = re.compile(
        r"(guardian|circuit[_\s-]?breaker|emergency|kill[_\s-]?switch|l1_paused|l2_|l3_)",
        re.IGNORECASE,
    )
    cnt, src, msg = _match_evidence(evidence, guard_pat)
    em_triggers = int(_safe_scalar(conn, "SELECT COUNT(*) FROM emergency_triggers") or 0)
    guard_detected = bool(risk.killed or cnt > 0 or em_triggers > 0)
    guard_src = (
        "sqlite:risk_state,emergency_triggers"
        if (risk.killed or em_triggers)
        else (src or "sqlite:risk_state")
    )
    items.append(
        _item(
            code="guardian_blocked",
            status="detected" if guard_detected else "ok",
            severity="critical" if risk.killed else ("high" if guard_detected else "ok"),
            as_of=as_of,
            evidence_source=guard_src,
            evidence_count=(1 if risk.killed else 0) + cnt + em_triggers,
            evidence_detail=msg or f"killed={risk.killed} emergency_triggers={em_triggers}",
        )
    )

    # 11. Paper mode active
    is_paper = mode == "paper"
    items.append(
        _item(
            code="paper_mode_active",
            status="detected" if is_paper else "ok",
            severity="info" if is_paper else "ok",
            as_of=as_of,
            evidence_source="config:mode",
            evidence_count=1 if is_paper else 0,
            evidence_detail=f"mode={mode} exchange={exchange_name}",
        )
    )

    # 12. Live account disabled
    orders_allowed = bool(ind.get("orders_allowed"))
    live_disabled = (mode == "live") and (not live_armed or risk.killed or not orders_allowed)
    items.append(
        _item(
            code="live_account_disabled",
            status="detected" if live_disabled else "ok",
            severity="high" if live_disabled else "ok",
            as_of=as_of,
            evidence_source="config:mode,header_indicators",
            evidence_count=1 if live_disabled else 0,
            evidence_detail=(
                f"mode={mode} live_armed={live_armed} orders_allowed={orders_allowed}"
            ),
        )
    )

    # 13. API rate limit hit
    rl_pat = re.compile(r"(rate[_\s-]?limit|429|too many requests|throttl)", re.IGNORECASE)
    cnt, src, msg = _match_evidence(evidence, rl_pat)
    items.append(
        _item(
            code="api_rate_limit_hit",
            status="detected" if cnt > 0 else "ok",
            severity="medium" if cnt > 0 else "ok",
            as_of=as_of,
            evidence_source=src or "sqlite:orders,mtb_feedback_outbox",
            evidence_count=cnt,
            evidence_detail=msg or "no HTTP 429 / rate-limit events recorded",
        )
    )

    # 14. Account state not synced yet
    has_reconcile_meta = any("reconcil" in k.lower() or "sync" in k.lower() for k in meta_map)
    not_synced = reconcile_state in ("unknown", "stale", "degraded") or (
        not has_reconcile_meta and total_orders == 0
    )
    items.append(
        _item(
            code="account_state_not_synced",
            status="detected" if not_synced else "ok",
            severity="medium" if not_synced else "ok",
            as_of=as_of,
            evidence_source="sqlite:meta,header_indicators",
            evidence_count=1 if not_synced else 0,
            evidence_detail=f"reconcile_state={reconcile_state} sync_meta={has_reconcile_meta}",
        )
    )

    # 15. Unknown / insufficient data
    status_reliable = bool(ind.get("status_reliable"))
    insufficient = (not status_reliable) or (
        total_signals == 0 and total_orders == 0 and not meta_map
    )
    items.append(
        _item(
            code="unknown_insufficient_data",
            status="unknown" if insufficient else "ok",
            severity="info" if insufficient else "ok",
            as_of=as_of,
            evidence_source="header_indicators,sqlite:meta",
            evidence_count=1 if insufficient else 0,
            evidence_detail=(
                f"status_reliable={status_reliable} signals={total_signals} "
                f"orders={total_orders} meta_keys={len(meta_map)}"
            ),
        )
    )

    summary = {
        "total": len(items),
        "critical": sum(
            1 for x in items if x["severity"] == "critical" and x["status"] == "detected"
        ),
        "high": sum(1 for x in items if x["severity"] == "high" and x["status"] == "detected"),
        "medium": sum(
            1 for x in items if x["severity"] == "medium" and x["status"] == "detected"
        ),
        "info": sum(
            1
            for x in items
            if x["severity"] == "info" and x["status"] in ("detected", "unknown")
        ),
        "ok": sum(1 for x in items if x["status"] == "ok"),
        "detected": sum(1 for x in items if x["status"] == "detected"),
        "unknown": sum(1 for x in items if x["status"] == "unknown"),
    }

    return {
        "as_of": as_of,
        "account_scope": account_scope,
        "mode": mode,
        "exchange": exchange_name,
        "status_reliable": status_reliable,
        "summary": summary,
        "items": items,
    }
