"""Rolling-window circuit breaker for venue failures (blocks new entries only)."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from datetime import UTC, datetime
from typing import Any

from signalpilot.config import AppConfig, SafetyConfig
from signalpilot.emergency.engine import EmergencyEngine, EmergencyLevel

logger = logging.getLogger(__name__)

CB_REASON = "circuit_breaker_tripped"
CB_DETAIL_KEY = "circuit_breaker"
META_EVENTS = "circuit_breaker.events"
META_TRIPPED_AT = "circuit_breaker.tripped_at"

_BALANCE = re.compile(r"insufficient\s+(balance|margin)|balance insufficient|200004", re.I)
_AUTH = re.compile(
    r"unauthorized|forbidden|invalid\s+api|permission|api.?key|400001|400003|400006|400007",
    re.I,
)
_TIMEOUT = re.compile(
    r"timeout|timed\s+out|connection\s+reset|network|temporarily unavailable",
    re.I,
)
_BENIGN_DEFINITE = re.compile(
    r"increment invalid|invalid size|below[_ ]min|min[_ ](amount|size)|precision|"
    r"order size|price.*invalid|already\s+(closed|filled|canceled|cancelled)|"
    r"position.*exist|no\s+position|reduceOnly|400100|300000",
    re.I,
)


def _get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return str(row[0]) if row is not None else None


def _set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    conn.commit()


def _load_events(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    raw = _get_meta(conn, META_EVENTS)
    if not raw:
        return []
    try:
        data = json.loads(raw)
        if not isinstance(data, list):
            return []
        out: list[dict[str, Any]] = []
        for item in data:
            if isinstance(item, (int, float)):
                out.append({"t": float(item), "signal_id": None})
            elif isinstance(item, dict) and "t" in item:
                out.append(
                    {
                        "t": float(item["t"]),
                        "signal_id": str(item["signal_id"]) if item.get("signal_id") else None,
                    }
                )
        return out
    except Exception:
        return []


def _save_events(conn: sqlite3.Connection, events: list[dict[str, Any]]) -> None:
    _set_meta(conn, META_EVENTS, json.dumps(events))


def is_systemic_order_failure(
    *,
    definite: bool = False,
    venue_info: Any | None = None,
    detail: str | None = None,
) -> bool:
    """True for failures that should trip the breaker (balance/auth/429/5xx/network).

    Per-order definite rejects (size/price/precision/min-size, already-closed) and
    benign cancel races do not count.
    """
    text = str(detail or "")
    http_status = getattr(venue_info, "http_status", None) if venue_info is not None else None
    official = str(getattr(venue_info, "official_code", None) or "") if venue_info else ""
    msg = str(getattr(venue_info, "message", None) or "") if venue_info else ""
    blob = " ".join(x for x in (text, msg, official) if x)

    if venue_info is not None and bool(getattr(venue_info, "is_rate_limited", False)):
        return True
    if http_status == 429 or official in {"429", "429000", "1015"}:
        return True
    if isinstance(http_status, int) and http_status >= 500:
        return True
    if _BALANCE.search(blob) or official == "200004":
        return True
    if _AUTH.search(blob):
        return True
    if _TIMEOUT.search(blob):
        return True
    definite_flag = definite or (
        venue_info is not None and bool(getattr(venue_info, "is_definite_reject", False))
    )
    if definite_flag:
        if _BENIGN_DEFINITE.search(blob):
            return False
        # Unknown definite business reject: still treat as non-systemic unless matched above.
        return False
    # Ambiguous / non-definite failure (often network) counts as systemic.
    return bool(blob.strip())


def should_count_order_failure(
    *,
    outcome: str,
    definite: bool = False,
    venue_info: Any | None = None,
    detail: str | None = None,
) -> bool:
    if outcome not in ("failure", "rejected"):
        return False
    return is_systemic_order_failure(
        definite=definite, venue_info=venue_info, detail=detail
    )


def record_circuit_failure(
    conn: sqlite3.Connection,
    *,
    safety: SafetyConfig,
    kind: str,
    signal_id: str | None = None,
) -> int:
    """Append one failure; count each signal at most once per rolling window."""
    if not safety.circuit_breaker:
        return 0
    now = time.time()
    window = float(safety.circuit_breaker_window_seconds)
    events = [e for e in _load_events(conn) if now - float(e["t"]) <= window]
    sid = str(signal_id) if signal_id else None
    if sid:
        for e in events:
            if e.get("signal_id") == sid:
                storage_audit(
                    conn,
                    action="circuit_failure_deduped",
                    detail=f"{kind} signal={sid} count={len(events)}",
                )
                return len(events)
    events.append({"t": now, "signal_id": sid})
    _save_events(conn, events)
    storage_audit(conn, action="circuit_failure", detail=f"{kind} count={len(events)}")
    return len(events)


def storage_audit(conn: sqlite3.Connection, *, action: str, detail: str) -> None:
    from signalpilot.storage import db as storage

    storage.append_risk_audit(conn, action=action, detail=detail)


def is_circuit_breaker_active(conn: sqlite3.Connection, safety: SafetyConfig) -> bool:
    if not safety.circuit_breaker:
        return False
    engine = EmergencyEngine(conn)
    if int(engine.level) >= int(EmergencyLevel.level_1) and str(engine.reason or "") == CB_REASON:
        return True
    return False


def maybe_trip_circuit_breaker(
    conn: sqlite3.Connection,
    cfg: AppConfig,
    *,
    failure_count: int,
    alert: Any | None = None,
) -> bool:
    """Trip breaker when failures exceed threshold; idempotent."""
    safety = cfg.safety
    if not safety.circuit_breaker or failure_count < safety.circuit_breaker_max_failures:
        return False
    engine = EmergencyEngine(conn)
    if is_circuit_breaker_active(conn, safety):
        return True
    engine.trigger(
        EmergencyLevel.level_1,
        reason=CB_REASON,
        detail=CB_DETAIL_KEY,
        trigger_key=f"circuit_breaker:{datetime.now(UTC).isoformat()}",
    )
    _set_meta(conn, META_TRIPPED_AT, str(time.time()))
    logger.error("circuit breaker tripped after %d failures", failure_count)
    if alert is not None:
        try:
            from signalpilot.notify import templates as tpl
            from signalpilot.notify.telegram_lang import alert_lang_for_config

            lang = alert_lang_for_config(cfg)
            text = tpl.render_circuit_breaker_tripped(
                failures=failure_count,
                window_s=safety.circuit_breaker_window_seconds,
                lang=lang,
            )
            alert("circuit_breaker_tripped", "safety", text, extra=CB_REASON)
        except Exception as exc:  # noqa: BLE001
            logger.warning("circuit breaker alert failed: %s", exc)
    return True


def maybe_auto_reset_circuit_breaker(
    conn: sqlite3.Connection,
    cfg: AppConfig,
    *,
    alert: Any | None = None,
) -> bool:
    """Clear circuit-breaker L1 after cooldown."""
    safety = cfg.safety
    if not safety.circuit_breaker:
        return False
    engine = EmergencyEngine(conn)
    if str(engine.reason or "") != CB_REASON:
        return False
    raw = _get_meta(conn, META_TRIPPED_AT)
    if not raw:
        return False
    try:
        tripped_at = float(raw)
    except ValueError:
        return False
    if time.time() - tripped_at < float(safety.circuit_breaker_cooldown_seconds):
        return False
    engine.clear_level_1(actor="system", source="circuit_breaker_cooldown")
    _save_events(conn, [])
    _set_meta(conn, META_TRIPPED_AT, "")
    logger.info("circuit breaker auto-reset after cooldown")
    if alert is not None:
        try:
            from signalpilot.notify import templates as tpl
            from signalpilot.notify.telegram_lang import alert_lang_for_config

            lang = alert_lang_for_config(cfg)
            text = tpl.render_circuit_breaker_reset(lang=lang)
            alert("circuit_breaker_reset", "safety", text, extra="auto_reset")
        except Exception as exc:  # noqa: BLE001
            logger.warning("circuit breaker reset alert failed: %s", exc)
    return True


def circuit_breaker_blocks_entries(conn: sqlite3.Connection, cfg: AppConfig) -> bool:
    """True only for NEW entries. Protective/close orders must never consult this."""
    if not cfg.safety.circuit_breaker:
        return False
    engine = EmergencyEngine(conn)
    if int(engine.level) < int(EmergencyLevel.level_1):
        return False
    return str(engine.reason or "") == CB_REASON