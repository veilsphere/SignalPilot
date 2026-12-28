"""Transactional feedback to MyTraderBot (outbox + HTTP)."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from signalpilot.storage import db as storage

logger = logging.getLogger(__name__)

ALLOWED_EVENTS = frozenset(
    {
        "SIGNAL_RECEIVED",
        "SIGNAL_REJECTED",
        "ORDER_SUBMITTED",
        "ORDER_FILLED",
        "ENTRY_EXPIRED",
        "POSITION_OPENED",
        "PROTECTION_CONFIRMED",
        "RISK_REJECTED",
        "EMERGENCY_TRIGGERED",
    }
)

LIFECYCLE_EVENTS = frozenset({"ORDER_FILLED", "ENTRY_EXPIRED"})
LIVE_MODE = "live"
EXCLUDED_EXECUTION_MODES = frozenset({"paper", "testnet", "backtest", "shadow"})
ENV_EXECUTION_EVENTS_API_KEY = "SIGNALPILOT_MTB_EXECUTION_EVENTS_API_KEY"
ENV_EXECUTION_EVENTS_API_KEY_FILE = "SIGNALPILOT_MTB_EXECUTION_EVENTS_API_KEY_FILE"
DEFAULT_MTB_BASE_URL = "https://mytraderbot.online/api/v1"
MAX_BACKOFF_SECONDS = 300.0
BOUNDED_CLIENT_ERROR_ATTEMPTS = 5
DELIVERY_POLL_SECONDS = 2.0
FILL_PAYLOAD_KEYS = (
    "signal_id",
    "event_type",
    "filled",
    "filled_at",
    "fill_price",
    "event_id",
)
EXPIRY_PAYLOAD_KEYS = (
    "signal_id",
    "event_type",
    "filled",
    "filled_at",
    "close_reason",
    "unfilled",
    "expired_at",
    "reason",
    "event_id",
)


def load_execution_events_api_key() -> str | None:
    """Dedicated write key for /ext/execution-events. Never falls back to the read key."""
    file_path = (os.environ.get(ENV_EXECUTION_EVENTS_API_KEY_FILE) or "").strip()
    if file_path:
        try:
            value = Path(file_path).read_text(encoding="utf-8").strip()
        except OSError:
            logger.warning("execution-events API key file could not be read")
            return None
        return value or None
    value = (os.environ.get(ENV_EXECUTION_EVENTS_API_KEY) or "").strip()
    return value or None


def stable_event_id(event_type: str, signal_id: str) -> str:
    return f"{event_type}:{signal_id}"


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime | None = None) -> str:
    return (dt or _utc_now()).isoformat()


def backoff_seconds(attempts: int) -> float:
    exp = min(20, max(0, int(attempts) - 1))
    return min(MAX_BACKOFF_SECONDS, float(2**exp))


def record_event(
    conn: sqlite3.Connection,
    event_type: str,
    payload: dict[str, Any],
    *,
    execution_mode: str | None = None,
) -> int:
    if event_type not in ALLOWED_EVENTS:
        raise ValueError(f"event_type not allowed: {event_type}")
    safe = {k: v for k, v in payload.items() if k not in ("api_key", "secret", "passphrase")}
    event_id = None
    if event_type in LIFECYCLE_EVENTS:
        signal_id = str(safe.get("signal_id") or "")
        safe.setdefault("event_type", event_type)
        if signal_id:
            safe.setdefault("event_id", stable_event_id(event_type, signal_id))
        event_id = str(safe["event_id"]) if safe.get("event_id") else None
        if event_type == "ENTRY_EXPIRED":
            safe.setdefault("filled", 0.0)
            safe.setdefault("filled_at", None)
            safe.setdefault("close_reason", "entry_expired")
            safe.setdefault("unfilled", True)
            safe.setdefault("reason", "entry_expired")
            safe.setdefault("expired_at", _iso())
    return storage.enqueue_feedback(
        conn,
        event_type=event_type,
        payload_json=json.dumps(safe),
        execution_mode=execution_mode,
        event_id=event_id,
    )


def _payload_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _as_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _signal_payload(conn: sqlite3.Connection, signal_id: str) -> dict[str, Any]:
    raw = storage.latest_signal_payload(conn, signal_id)
    return _payload_dict(raw)


def signal_is_explicitly_paper_or_shadow(conn: sqlite3.Connection, signal_id: str) -> bool:
    """True only when stored signal metadata explicitly marks paper or shadow."""
    data = _signal_payload(conn, signal_id)
    if not data:
        return False
    raw = data.get("raw") if isinstance(data.get("raw"), dict) else data
    channel = str(data.get("channel") or raw.get("channel") or "").strip().lower()
    if channel in {"paper", "shadow"}:
        return True
    source = str(raw.get("source") or "").strip().lower()
    if source and "shadow" in source:
        return True
    if source and "paper" in source and "inactive" not in source:
        return True
    for key in ("paper", "is_paper", "isPaper", "shadow", "is_shadow", "isShadow"):
        if raw.get(key) is True or data.get(key) is True:
            return True
    mode = str(raw.get("mode") or data.get("mode") or "").strip().lower()
    if mode in {"paper", "shadow"}:
        return True
    return False


def execution_mode_for_signal(
    conn: sqlite3.Connection,
    signal_id: str,
    *,
    recorded_mode: str | None = None,
) -> str | None:
    """Resolve SignalPilot execution mode. Fail closed (None) when unknown."""
    if recorded_mode:
        mode = str(recorded_mode).strip().lower()
        return mode or None
    snaps = storage.list_decision_snapshots(conn, signal_id=signal_id, limit=20)
    for snap in snaps:
        mode = str(snap.get("mode") or "").strip().lower()
        if mode:
            return mode
    return None


def _entry_orders(conn: sqlite3.Connection, signal_id: str) -> list[dict[str, Any]]:
    return [
        row
        for row in storage.list_orders_for_signal(conn, signal_id)
        if str(row.get("leg") or "entry") == "entry"
    ]


def _audit_time(conn: sqlite3.Connection, action: str, signal_id: str) -> str | None:
    prefix = "signal=" + signal_id
    row = conn.execute(
        "SELECT created_at FROM risk_audit WHERE action = ? "
        "AND (detail = ? OR substr(detail, 1, ?) = ?) ORDER BY id ASC LIMIT 1",
        (action, prefix, len(prefix) + 1, prefix + " "),
    ).fetchone()
    return str(row[0]) if row else None


def reconstruct_fill_fields(
    conn: sqlite3.Connection, signal_id: str, payload: dict[str, Any]
) -> dict[str, Any]:
    processed = storage.get_processed(conn, signal_id)
    pos = storage.get_position(conn, signal_id)
    filled = _as_float(payload.get("filled"))
    fill_price = _as_float(payload.get("fill_price"))
    filled_at = payload.get("filled_at") or (processed.filled_at if processed else None)
    filled_entry = None
    for row in _entry_orders(conn, signal_id):
        qty = _as_float(row.get("filled")) or 0.0
        if qty > 0:
            filled_entry = row
            break
    if filled is None or filled <= 0:
        if pos and _as_float(pos.get("qty")):
            filled = float(pos["qty"])
        elif filled_entry is not None:
            filled = _as_float(filled_entry.get("filled"))
    if fill_price is None or fill_price <= 0:
        if pos and _as_float(pos.get("entry_price")):
            fill_price = float(pos["entry_price"])
        elif filled_entry is not None:
            fill_price = _as_float(filled_entry.get("price"))
    if not filled_at:
        filled_at = _audit_time(conn, "late_fill_protected", signal_id)
    if not filled_at and filled_entry is not None:
        filled_at = filled_entry.get("updated_at")
    return {
        "signal_id": signal_id,
        "event_type": "ORDER_FILLED",
        "filled": filled,
        "filled_at": filled_at,
        "fill_price": fill_price,
        "event_id": payload.get("event_id") or stable_event_id("ORDER_FILLED", signal_id),
    }


def reconstruct_expiry_fields(
    conn: sqlite3.Connection, signal_id: str, payload: dict[str, Any]
) -> dict[str, Any]:
    processed = storage.get_processed(conn, signal_id)
    expired_at = payload.get("expired_at") or _audit_time(conn, "entry_expired", signal_id)
    if not expired_at and processed is not None:
        expired_at = processed.last_seen_at
    if not expired_at:
        orders = _entry_orders(conn, signal_id)
        if orders:
            expired_at = orders[-1].get("updated_at")
    return {
        "signal_id": signal_id,
        "event_type": "ENTRY_EXPIRED",
        "filled": 0.0,
        "filled_at": None,
        "close_reason": "entry_expired",
        "unfilled": True,
        "expired_at": expired_at,
        "reason": "entry_expired",
        "event_id": payload.get("event_id") or stable_event_id("ENTRY_EXPIRED", signal_id),
    }


def build_delivery_payload(
    conn: sqlite3.Connection, event_type: str, payload: dict[str, Any]
) -> tuple[dict[str, Any] | None, str | None]:
    signal_id = payload.get("signal_id")
    if signal_id is None or str(signal_id) == "":
        return None, "missing_signal_id"
    signal_id = str(signal_id)
    if event_type == "ORDER_FILLED":
        body = reconstruct_fill_fields(conn, signal_id, payload)
        filled = _as_float(body.get("filled"))
        price = _as_float(body.get("fill_price"))
        if filled is None or filled <= 0:
            return None, "filled_not_positive"
        if price is None or price <= 0:
            return None, "fill_price_not_positive"
        if not body.get("filled_at"):
            return None, "missing_filled_at"
        body["filled"] = float(filled)
        body["fill_price"] = float(price)
        body["signal_id"] = signal_id
        return {k: body[k] for k in FILL_PAYLOAD_KEYS}, None
    if event_type == "ENTRY_EXPIRED":
        body = reconstruct_expiry_fields(conn, signal_id, payload)
        if not body.get("expired_at"):
            return None, "missing_expired_at"
        body["signal_id"] = signal_id
        return {k: body[k] for k in EXPIRY_PAYLOAD_KEYS}, None
    return None, "event_type_not_deliverable"


def verify_expired_unfilled(conn: sqlite3.Connection, signal_id: str) -> str | None:
    """Return None when expiry is verified; otherwise a skip reason."""
    processed = storage.get_processed(conn, signal_id)
    if processed is None:
        return "unknown_signal"
    pos = storage.get_position(conn, signal_id)
    if processed.filled_at:
        return "signal_already_filled"
    if storage.is_position_open(pos):
        return "position_exists"
    if pos is not None and (_as_float(pos.get("qty")) or 0.0) > 0:
        return "position_exists"
    orders = _entry_orders(conn, signal_id)
    if not orders:
        return "no_entry_orders"
    cancelled = {"cancelled", "canceled", "expired", "rejected"}
    for row in orders:
        filled = _as_float(row.get("filled")) or 0.0
        if filled > 0:
            return "entry_has_fills"
        status = str(row.get("status") or "").strip().lower()
        if status not in cancelled:
            return "entry_not_cancelled"
    reason = (processed.local_close_reason or "").strip().lower()
    status = (processed.last_status or "").strip().lower()
    if reason != "entry_expired" and status != "expired":
        # Older expirations were recorded only in the audit log.
        if not _audit_time(conn, "entry_expired", signal_id):
            return "not_marked_expired"
    return None


def _http_client(
    base_url: str, transport: httpx.BaseTransport | None = None
) -> httpx.Client:
    return httpx.Client(
        base_url=base_url.rstrip("/"),
        transport=transport,
        timeout=20.0,
        follow_redirects=False,
    )


def post_execution_event(
    client: httpx.Client,
    *,
    api_key: str,
    payload: dict[str, Any],
) -> httpx.Response:
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    return client.post(
        "/ext/execution-events",
        content=json.dumps(payload).encode("utf-8"),
        headers=headers,
    )


def _response_summary(resp: httpx.Response) -> dict[str, Any]:
    body: dict[str, Any] = {}
    try:
        parsed = resp.json()
        if isinstance(parsed, dict):
            body = parsed
    except Exception:  # noqa: BLE001
        body = {}
    return {
        "http_status": resp.status_code,
        "ok": body.get("ok"),
        "applied": body.get("applied"),
        "reason": body.get("reason") or body.get("error") or body.get("detail"),
    }


def _classify_status(status: int) -> str:
    if status == 200:
        return "success"
    if status == 409:
        return "terminal"
    if status in (401, 403):
        return "auth"
    if status in (404, 422):
        return "bounded"
    if status == 429 or status >= 500:
        return "retry"
    if 300 <= status < 400:
        return "retry"
    return "retry"


def deliver_lifecycle_events(
    conn: sqlite3.Connection,
    *,
    base_url: str,
    api_key: str | None,
    transport: httpx.BaseTransport | None = None,
    limit: int = 100,
    now: datetime | None = None,
) -> int:
    """Send due LIVE lifecycle events. Does not hold a DB transaction during HTTP."""
    if not api_key:
        return 0
    sent = 0
    now_dt = now or _utc_now()
    rows = storage.list_pending_lifecycle_feedback(
        conn, limit=limit, now_iso=now_dt.isoformat(), live_only=True
    )
    if not rows:
        return 0
    client = _http_client(base_url, transport)
    try:
        for row in rows:
            event_type = str(row["event_type"])
            payload = _payload_dict(row.get("payload_json"))
            signal_id = str(payload.get("signal_id") or "")
            mode = execution_mode_for_signal(
                conn, signal_id, recorded_mode=row.get("execution_mode")
            )
            if mode != LIVE_MODE:
                continue
            if signal_id and signal_is_explicitly_paper_or_shadow(conn, signal_id):
                storage.mark_feedback_terminal(
                    conn, int(row["id"]), error="paper_or_shadow_signal"
                )
                continue
            body, err = build_delivery_payload(conn, event_type, payload)
            if body is None:
                storage.mark_feedback_terminal(conn, int(row["id"]), error=err)
                logger.warning(
                    "execution-event skipped id=%s type=%s reason=%s",
                    row["id"],
                    event_type,
                    err,
                )
                continue
            try:
                resp = post_execution_event(client, api_key=api_key, payload=body)
            except httpx.HTTPError as exc:
                attempts = int(row.get("attempts") or 0) + 1
                nxt = now_dt + timedelta(seconds=backoff_seconds(attempts))
                storage.schedule_feedback_retry(
                    conn,
                    int(row["id"]),
                    attempts=attempts,
                    next_attempt_at=nxt.isoformat(),
                    error=type(exc).__name__,
                )
                logger.warning(
                    "execution-event network error id=%s type=%s",
                    row["id"],
                    event_type,
                )
                continue
            kind = _classify_status(resp.status_code)
            if kind == "success":
                storage.mark_feedback_sent(conn, int(row["id"]))
                sent += 1
                continue
            if kind == "terminal":
                storage.mark_feedback_terminal(
                    conn, int(row["id"]), error=f"http_{resp.status_code}"
                )
                logger.warning(
                    "execution-event terminal id=%s http=%s",
                    row["id"],
                    resp.status_code,
                )
                continue
            attempts = int(row.get("attempts") or 0) + 1
            if kind == "bounded" and attempts >= BOUNDED_CLIENT_ERROR_ATTEMPTS:
                storage.mark_feedback_terminal(
                    conn, int(row["id"]), error=f"http_{resp.status_code}"
                )
                logger.warning(
                    "execution-event bounded-terminal id=%s http=%s",
                    row["id"],
                    resp.status_code,
                )
                continue
            nxt = now_dt + timedelta(seconds=backoff_seconds(attempts))
            storage.schedule_feedback_retry(
                conn,
                int(row["id"]),
                attempts=attempts,
                next_attempt_at=nxt.isoformat(),
                error=f"http_{resp.status_code}",
            )
            logger.warning(
                "execution-event retry id=%s http=%s",
                row["id"],
                resp.status_code,
            )
    finally:
        client.close()
    return sent


def flush_outbox(
    conn: sqlite3.Connection,
    *,
    base_url: str,
    api_key: str | None,
    transport: httpx.BaseTransport | None = None,
) -> int:
    """POST pending lifecycle events only. Legacy rows stay untouched."""
    return deliver_lifecycle_events(
        conn, base_url=base_url, api_key=api_key, transport=transport
    )


class ExecutionEventDelivery:
    """Background sender with its own SQLite connection."""

    def __init__(
        self,
        *,
        db_path: Path,
        base_url: str,
        api_key: str,
        transport: httpx.BaseTransport | None = None,
        interval_s: float = DELIVERY_POLL_SECONDS,
    ) -> None:
        self.db_path = Path(db_path)
        self.base_url = base_url
        self._api_key = api_key
        self.transport = transport
        self.interval_s = interval_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="signalpilot-mtb-execution-events", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)
        self._thread = None

    def _run(self) -> None:
        conn = storage.connect(self.db_path)
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            storage.init_schema(conn)
            while not self._stop.is_set():
                try:
                    deliver_lifecycle_events(
                        conn,
                        base_url=self.base_url,
                        api_key=self._api_key,
                        transport=self.transport,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("execution-event delivery tick failed: %s", type(exc).__name__)
                self._stop.wait(self.interval_s)
        finally:
            conn.close()


def _open_live_fill_candidate(
    conn: sqlite3.Connection, signal_id: str
) -> tuple[dict[str, Any] | None, str | None]:
    pos = storage.get_position(conn, signal_id)
    if not storage.is_position_open(pos):
        return None, "no_open_position"
    mode = execution_mode_for_signal(conn, signal_id)
    if mode != LIVE_MODE:
        return None, "mode_not_live" if mode else "mode_unknown"
    if signal_is_explicitly_paper_or_shadow(conn, signal_id):
        return None, "paper_or_shadow_signal"
    confirmed = any(
        (_as_float(row.get("filled")) or 0.0) > 0
        and row.get("exchange_order_id")
        and str(row.get("exchange_order_id")) != "None"
        for row in _entry_orders(conn, signal_id)
    )
    if not confirmed:
        return None, "no_exchange_confirmed_fill"
    body, err = build_delivery_payload(conn, "ORDER_FILLED", {"signal_id": signal_id})
    if body is None:
        return None, err
    return body, None


def _expired_candidate(
    conn: sqlite3.Connection, signal_id: str
) -> tuple[dict[str, Any] | None, str | None]:
    reason = verify_expired_unfilled(conn, signal_id)
    if reason:
        return None, reason
    mode = execution_mode_for_signal(conn, signal_id)
    if mode != LIVE_MODE:
        return None, "mode_not_live" if mode else "mode_unknown"
    if signal_is_explicitly_paper_or_shadow(conn, signal_id):
        return None, "paper_or_shadow_signal"
    body, err = build_delivery_payload(conn, "ENTRY_EXPIRED", {"signal_id": signal_id})
    if body is None:
        return None, err
    return body, None


def backfill_execution_events(
    conn: sqlite3.Connection,
    *,
    expired_ids: list[str],
    open_positions: bool,
    dry_run: bool,
    base_url: str,
    api_key: str | None,
    transport: httpx.BaseTransport | None = None,
) -> list[dict[str, Any]]:
    """Send only named expiries and/or currently open live fills. Never flushes the outbox."""
    results: list[dict[str, Any]] = []
    jobs: list[tuple[str, str]] = []
    for sid in expired_ids:
        jobs.append(("ENTRY_EXPIRED", sid))
    if open_positions:
        for pos in storage.list_open_positions(conn):
            jobs.append(("ORDER_FILLED", str(pos["signal_id"])))

    client = None if dry_run else _http_client(base_url, transport)
    try:
        for event_type, signal_id in jobs:
            if event_type == "ENTRY_EXPIRED":
                body, err = _expired_candidate(conn, signal_id)
            else:
                body, err = _open_live_fill_candidate(conn, signal_id)
            item: dict[str, Any] = {
                "signal_id": signal_id,
                "event_type": event_type,
                "dry_run": dry_run,
            }
            if body is None:
                item.update({"ok": False, "reason": err, "http_status": None})
                results.append(item)
                continue
            item["event_id"] = body["event_id"]
            if dry_run:
                item.update({"ok": True, "reason": "dry_run", "http_status": None, "payload": body})
                results.append(item)
                continue
            if not api_key or client is None:
                item.update({"ok": False, "reason": "missing_dedicated_key", "http_status": None})
                results.append(item)
                continue
            try:
                resp = post_execution_event(client, api_key=api_key, payload=body)
            except httpx.HTTPError as exc:
                item.update(
                    {
                        "ok": False,
                        "reason": type(exc).__name__,
                        "http_status": None,
                    }
                )
                results.append(item)
                continue
            summary = _response_summary(resp)
            item.update(summary)
            item["ok"] = bool(summary.get("ok")) if summary.get("ok") is not None else (
                resp.status_code == 200
            )
            if resp.status_code == 200:
                event_id = str(body["event_id"])
                existing = storage.get_feedback_by_event_id(conn, event_id)
                if existing is None:
                    storage.enqueue_feedback(
                        conn,
                        event_type=event_type,
                        payload_json=json.dumps(body),
                        execution_mode=LIVE_MODE,
                        event_id=event_id,
                    )
                    existing = storage.get_feedback_by_event_id(conn, event_id)
                if existing is not None:
                    storage.mark_feedback_sent(conn, int(existing["id"]))
            results.append(item)
    finally:
        if client is not None:
            client.close()
    return results
