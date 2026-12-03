"""Mirror MyTraderBot site closes onto the exchange, safely.

When the site reports a signal as closed / cancelled / expired (TP then close,
SL, manual close, expiry), the trader closes what is left of *that* signal's
trade on the venue: cancel unfilled entries, flatten the remaining qty with a
reduce-only market order, and only then cancel its SL/TP (``handle_site_close``).

Safety rules:

* Only an explicit terminal status from the API counts. A failed / empty poll,
  an outage, or a signal missing from the open list never closes anything; a
  missing signal is only *watched* and re-checked with ``GET /ext/signals/{id}``.
* Debounce: the terminal status must be seen on ``exits.close_confirm_polls``
  separate polls (default 2). A reopen on the site resets the count.
* Per signal: only this signal's qty is reduced (netted symbols stay correct),
  capped by the venue position so a stale local qty cannot over-close.
* Persisted in ``site_close_mirror``: survives restarts and is idempotent.
* A failed flatten keeps SL/TP in place and retries with backoff.
* Runs during stop-all / pause: it only reduces risk.
* ``exits.close_dry_run`` records and notifies without sending orders.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from signalpilot.notify import templates as tpl
from signalpilot.signals.models import NormalizedSignal
from signalpilot.storage import db as storage

logger = logging.getLogger(__name__)

TERMINAL_STATUSES = frozenset({"closed", "cancelled", "expired"})
LIVE_STATUSES = frozenset({"open", "partial"})
AUDIT_REASON = "mirrored_source_close"

# Pacing: these are MTB lookups / venue closes per poll tick, never bursts.
MAX_CONFIRM_LOOKUPS_PER_TICK = 2
MAX_CLOSES_PER_TICK = 2
RETRY_BASE_SECONDS = 30.0
RETRY_MAX_SECONDS = 600.0
LOOKUP_BACKOFF_MAX_SECONDS = 600.0  # ~10 min cap for GET-by-id UNKNOWN retries

_SCHEMA = """
CREATE TABLE IF NOT EXISTS site_close_mirror (
    signal_id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    source TEXT,
    site_status TEXT,
    close_reason TEXT,
    closed_at TEXT,
    confirmations INTEGER NOT NULL DEFAULT 0,
    first_seen_at TEXT,
    last_seen_at TEXT,
    next_check_at TEXT,
    lookup_failures INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    last_error TEXT,
    result TEXT,
    done_at TEXT,
    updated_at TEXT
)
"""

# States: watching -> confirmed -> done | dry_run ; watching/confirmed -> reopened
BLOCKING_STATES = ("watching", "confirmed", "done", "dry_run")


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(_SCHEMA)
    conn.commit()


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat()


def _parse(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def get_row(conn: sqlite3.Connection, signal_id: str) -> dict[str, Any] | None:
    ensure_schema(conn)
    cur = conn.execute("SELECT * FROM site_close_mirror WHERE signal_id = ?", (signal_id,))
    row = cur.fetchone()
    if row is None:
        return None
    if isinstance(row, sqlite3.Row):
        return dict(row)
    cols = [d[0] for d in cur.description]
    return dict(zip(cols, row, strict=False))


def is_site_closed(conn: sqlite3.Connection, signal_id: str) -> bool:
    """True once the site explicitly reported this signal terminal (not reopened)."""
    row = get_row(conn, signal_id)
    return bool(
        row and row.get("state") in BLOCKING_STATES and int(row.get("confirmations") or 0) >= 1
    )


def venue_abs_qty(pos: dict[str, Any] | None) -> float | None:
    """Absolute venue position size, 0 when flat, None when the shape is unknown."""
    if pos is None:
        return 0.0
    for key in ("contracts", "size", "amount", "qty"):
        if pos.get(key) is not None:
            try:
                return abs(float(pos[key]))
            except (TypeError, ValueError):
                return None
    return None


def telegram_notifier_from_env(cfg: Any) -> Callable[..., None] | None:
    """Best-effort, send-only Telegram alert to the first admin chat (outbox queue)."""
    try:
        notifications = cfg.notifications
        if not (notifications.enabled and notifications.telegram):
            return None
        chat_ids = list(notifications.telegram_chat_ids or [])
        from signalpilot.notify.telegram import TelegramNotifier
        from signalpilot.notify.telegram_poll import telegram_token_from_env

        token = telegram_token_from_env()
        if not token or not chat_ids:
            return None
        data_dir = getattr(cfg, "data_dir", None) or "data"
        notifier = TelegramNotifier(
            token=token,
            allowed_chat_ids=chat_ids,
            data_dir=data_dir,
            use_outbox=True,
        )
        notifier.start_outbox_sender()
    except Exception as exc:  # noqa: BLE001 - notifications are optional
        logger.debug("close mirror telegram disabled: %s", exc)
        return None
    admin = int(chat_ids[0])

    def _send(text: str, **kwargs: Any) -> None:
        try:
            notifier.send(text, chat_id=admin, level="CRITICAL", **kwargs)
        except Exception as exc:  # noqa: BLE001
            logger.warning("close mirror telegram send failed: %s", exc)

    return _send


class SiteCloseMirror:
    def __init__(
        self,
        manager: Any,
        *,
        client: Any | None = None,
        notify: Callable[[str], None] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.manager = manager
        self.conn: sqlite3.Connection = manager.conn
        self.config = manager.config
        self.client = client
        self.notify = notify
        self._clock = clock or (lambda: datetime.now(UTC))
        ensure_schema(self.conn)

    # -- config ---------------------------------------------------------------------

    @property
    def enabled(self) -> bool:
        exits = self.config.exits
        follow = bool(getattr(self.config.signals, "follow_api", False))
        return bool(exits.honor_site_close or follow)

    @property
    def confirm_polls(self) -> int:
        configured = max(1, int(getattr(self.config.exits, "close_confirm_polls", 2)))
        if self.dry_run:
            return configured
        return max(2, configured)

    @property
    def dry_run(self) -> bool:
        return bool(getattr(self.config.exits, "close_dry_run", False))

    @property
    def _min_gap(self) -> timedelta:
        """Two confirmations must come from separate polls, not one response."""
        interval = max(5, int(self.config.signals.poll_interval_seconds))
        return timedelta(seconds=max(4.0, interval * 0.6))

    # -- exposure ---------------------------------------------------------------------

    def has_exposure(self, signal_id: str) -> bool:
        if storage.is_position_open(storage.get_position(self.conn, signal_id)):
            return True
        if any(o.get("signal_id") == signal_id for o in storage.list_open_orders(self.conn)):
            return True
        return signal_id in getattr(self.manager, "_symbol_by_signal", {})

    # -- persistence -----------------------------------------------------------------

    def _write(self, signal_id: str, **fields: Any) -> None:
        now = _iso(self._clock())
        fields["updated_at"] = now
        row = get_row(self.conn, signal_id)
        if row is None:
            fields.setdefault("first_seen_at", now)
            cols = ["signal_id", *fields]
            self.conn.execute(
                f"INSERT INTO site_close_mirror ({', '.join(cols)}) "
                f"VALUES ({', '.join('?' for _ in cols)})",
                (signal_id, *fields.values()),
            )
        else:
            sets = ", ".join(f"{k} = ?" for k in fields)
            self.conn.execute(
                f"UPDATE site_close_mirror SET {sets} WHERE signal_id = ?",
                (*fields.values(), signal_id),
            )
        self.conn.commit()

    def _audit(self, action: str, signal_id: str, detail: str) -> None:
        text = f"signal={signal_id} {detail}"[:500]
        try:
            storage.append_risk_audit(self.conn, action=action, detail=text)
        except Exception as exc:  # noqa: BLE001
            logger.warning("close mirror risk audit failed: %s", exc)
        try:
            from signalpilot.operator_audit import append_operator_audit

            append_operator_audit(
                self.conn,
                action=action,
                category="trade",
                actor="trader",
                source="mtb",
                detail=text,
                reason=AUDIT_REASON,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("close mirror operator audit failed: %s", exc)

    def _alert_lang(self) -> str:
        from signalpilot.notify.telegram_lang import alert_lang_for_config

        return alert_lang_for_config(self.config)

    def _notify(self, text: str) -> None:
        if self.notify is None:
            return
        try:
            self.notify(text)
        except Exception as exc:  # noqa: BLE001
            logger.warning("close mirror notify failed: %s", exc)

    # -- observations ------------------------------------------------------------------

    def observe(self, signal: NormalizedSignal, *, confirm: bool = False) -> dict[str, Any]:
        """Feed every explicit signal state from a successful poll or GET.

        ``confirm=True`` is reserved for ``GET /ext/signals/{id}`` results used as
        the second confirmation (a close may appear in only one list poll).
        """
        if signal.status == "closed":
            return self.observe_close(signal, confirm=confirm)
        if signal.status in ("cancelled", "expired"):
            # honour_site_close applies to explicit ``closed`` only; cancel/expire
            # are handled by the manager (pending cancel / alert, never blind flatten).
            return {"ok": True, "action": "deferred_cancel_or_expire", "status": signal.status}
        if signal.status in LIVE_STATUSES:
            return self.observe_open(signal)
        return {"ok": True, "action": "ignored"}

    def observe_close(self, signal: NormalizedSignal, *, confirm: bool = False) -> dict[str, Any]:
        """The API explicitly reported this signal ``closed``."""
        if signal.status != "closed":
            return {"ok": False, "reason": "not_closed"}
        now = self._clock()
        row = get_row(self.conn, signal.id)
        state = (row or {}).get("state")
        if state in ("done", "dry_run"):
            return {"ok": True, "action": "already_" + str(state)}
        exposure = self.has_exposure(signal.id)
        details = {
            "site_status": signal.status,
            "close_reason": signal.close_reason,
            "closed_at": signal.closed_at.isoformat() if signal.closed_at else None,
            "last_seen_at": _iso(now),
            "source": "get" if confirm else "explicit",
        }
        if row is None or state == "reopened" or int(row.get("confirmations") or 0) <= 0:
            confirmations = 1
        elif confirm:
            confirmations = int(row.get("confirmations") or 0)
            last_seen = _parse(row.get("last_seen_at"))
            if last_seen is None or now - last_seen >= self._min_gap:
                confirmations += 1
            else:
                details["last_seen_at"] = row.get("last_seen_at")
        else:
            # List-poll re-delivery must not count as the second confirmation.
            confirmations = int(row.get("confirmations") or 0)
            details["last_seen_at"] = row.get("last_seen_at") or details["last_seen_at"]
        if not exposure:
            # Nothing on the venue: remember the close so it is never entered later.
            self._write(
                signal.id,
                state="done",
                confirmations=confirmations,
                result="no_exposure",
                done_at=_iso(now),
                **details,
            )
            return {"ok": True, "action": "recorded_no_exposure"}
        new_state = "confirmed" if confirmations >= self.confirm_polls else "watching"
        write_fields = {
            "state": new_state,
            "confirmations": confirmations,
            **details,
        }
        # Do not push the GET confirmation window out on list re-deliveries.
        first_sight = (
            confirm
            or row is None
            or state == "reopened"
            or int((row or {}).get("confirmations") or 0) <= 0
        )
        if first_sight:
            write_fields["next_check_at"] = _iso(now + self._min_gap)
        self._write(signal.id, **write_fields)
        if new_state == "confirmed" and state != "confirmed":
            logger.info(
                "site close confirmed signal=%s status=%s reason=%s (%d polls)",
                signal.id,
                signal.status,
                signal.close_reason,
                confirmations,
            )
        return {"ok": True, "action": new_state, "confirmations": confirmations}

    def observe_missing(self, signal_id: str) -> dict[str, Any]:
        """Missing from the open list: NOT a close. Only schedule an explicit re-check."""
        row = get_row(self.conn, signal_id)
        if row is not None and row.get("state") not in ("reopened",):
            return {"ok": True, "action": "already_tracked"}
        if not self.has_exposure(signal_id):
            return {"ok": True, "action": "ignored_no_exposure"}
        self._write(
            signal_id,
            state="watching",
            source="inferred",
            confirmations=0,
            next_check_at=_iso(self._clock()),
            lookup_failures=0,
        )
        logger.info("signal %s missing from open list: will verify with the API", signal_id)
        return {"ok": True, "action": "watching"}

    def observe_open(self, signal: NormalizedSignal) -> dict[str, Any]:
        row = get_row(self.conn, signal.id)
        if row is None or row.get("state") not in ("watching", "confirmed"):
            return {"ok": True, "action": "ignored"}
        self._write(
            signal.id,
            state="reopened",
            confirmations=0,
            site_status=signal.status,
            last_seen_at=_iso(self._clock()),
        )
        if int(row.get("confirmations") or 0) > 0:
            self._audit("site_close_reverted", signal.id, f"status={signal.status}")
        return {"ok": True, "action": "reopened"}

    # -- tick --------------------------------------------------------------------------

    def tick(self) -> dict[str, Any]:
        """Run once per poll cycle (same thread as the poller)."""
        out: dict[str, Any] = {"lookups": 0, "closes": []}
        if not self.enabled:
            return out
        ensure_schema(self.conn)
        out["lookups"] = self._confirm_watching()
        out["closes"] = self._execute_confirmed()
        return out

    def _rows(self, state: str) -> list[dict[str, Any]]:
        cur = self.conn.execute(
            "SELECT signal_id FROM site_close_mirror WHERE state = ? ORDER BY updated_at",
            (state,),
        )
        rows = []
        for r in cur.fetchall():
            row = get_row(self.conn, r[0])
            if row:
                rows.append(row)
        return rows

    def _confirm_watching(self) -> int:
        if self.client is None:
            return 0
        now = self._clock()
        lookups = 0
        for row in self._rows("watching"):
            if lookups >= MAX_CONFIRM_LOOKUPS_PER_TICK:
                break
            sid = row["signal_id"]
            if not self.has_exposure(sid):
                self._write(sid, state="done", result="no_exposure", done_at=_iso(now))
                continue
            due = _parse(row.get("next_check_at"))
            if due is not None and due > now:
                continue
            lookups += 1
            try:
                fresh = self.client.get_signal(sid)
            except Exception as exc:  # noqa: BLE001 - outage / 403 / 404 is never a close
                from signalpilot.execution import mtb_lookup as ml
                from signalpilot.signals.client import MtbClientError

                fails = int(row.get("lookup_failures") or 0) + 1
                wait = min(
                    LOOKUP_BACKOFF_MAX_SECONDS,
                    ml.backoff_seconds(
                        fails,
                        base=self._min_gap.total_seconds(),
                        cap=LOOKUP_BACKOFF_MAX_SECONDS,
                    ),
                )
                status_code = getattr(exc, "status_code", None)
                if isinstance(exc, MtbClientError) or ml.is_unknown_lookup_error(exc):
                    # 403/404 (incl. delayed / not_found) and timeouts: keep watching.
                    # Delayed must not count toward the persistent unreachable alert.
                    kind = ml.lookup_error_kind(exc)
                    rc = getattr(self.manager.config, "reconciler", None)
                    alert_checks = int(
                        getattr(rc, "persistent_404_alert_checks", 3) or 3
                    )
                    pos_row = storage.get_position(self.conn, sid) or {}
                    held = self.has_exposure(sid)
                    notify = None
                    if held:
                        held_sid = sid
                        alerts = getattr(self.manager, "trade_alerts", None)

                        def _unreachable_notify(
                            text: str,
                            *,
                            _sid: str = held_sid,
                            _alerts: Any = alerts,
                        ) -> None:
                            # Prefer TradeAlerts so alert_keys dedupe across restarts.
                            if _alerts is not None:
                                _alerts.alert(
                                    "signal_unreachable", _sid, text, extra="404"
                                )
                            else:
                                self._notify(text)

                        notify = _unreachable_notify
                    ml.record_lookup_failure(
                        self.conn,
                        sid,
                        status_code=int(status_code) if status_code is not None else None,
                        now=now,
                        held=held,
                        alert_checks=alert_checks,
                        min_span_seconds=15 * 60,
                        notify=notify,
                        lang=self._alert_lang(),
                        symbol=str(pos_row.get("symbol") or sid),
                        side=pos_row.get("side"),
                        error=str(exc),
                        kind=kind,
                    )
                self._write(
                    sid,
                    lookup_failures=fails,
                    next_check_at=_iso(now + timedelta(seconds=wait)),
                    last_error=f"lookup: {exc}"[:300],
                )
                logger.warning("site close re-check failed signal=%s: %s", sid, exc)
                continue
            if fresh is None or fresh.id != sid:
                continue
            from signalpilot.execution import mtb_lookup as ml

            ml.record_lookup_success(self.conn, sid)
            self._write(sid, lookup_failures=0)
            self.observe(fresh, confirm=True)
        return lookups

    def _stub(self, row: dict[str, Any]) -> NormalizedSignal:
        sid = row["signal_id"]
        loader = getattr(self.manager, "_load_signal", None)
        base = loader(sid) if callable(loader) else None
        status = row.get("site_status") or "closed"
        if base is None:
            pos = storage.get_position(self.conn, sid) or {}
            symbol = pos.get("symbol") or next(
                (
                    o.get("symbol")
                    for o in storage.list_open_orders(self.conn)
                    if o.get("signal_id") == sid and o.get("symbol")
                ),
                None,
            )
            return NormalizedSignal(
                id=sid,
                status=status,
                side=pos.get("side") if pos.get("side") in ("long", "short") else None,
                symbol=symbol,
                close_reason=row.get("close_reason"),
                raw={"id": sid, "status": status},
            )
        return base.model_copy(update={"status": status, "close_reason": row.get("close_reason")})

    def _cap_to_venue(self, signal_id: str) -> None:
        """Never close more than the venue holds (e.g. a TP filled we have not seen)."""
        pos = storage.get_position(self.conn, signal_id)
        if not storage.is_position_open(pos):
            return
        fetch = getattr(self.manager.adapter, "fetch_position", None)
        if not callable(fetch):
            return
        venue = fetch(pos["symbol"])  # raises -> caller retries later; protection kept
        venue_qty = venue_abs_qty(venue)
        if venue_qty is None:
            return
        venue_side = (venue or {}).get("side")
        if venue_side in ("long", "short") and venue_side != pos.get("side"):
            venue_qty = 0.0
        local_qty = float(pos.get("qty") or 0.0)
        if venue_qty + 1e-12 < local_qty:
            storage.upsert_position(
                self.conn,
                signal_id=signal_id,
                symbol=pos["symbol"],
                side=pos.get("side"),
                qty=venue_qty,
                entry_price=pos.get("entry_price"),
                status=pos.get("status") or "open",
                has_stop=bool(pos.get("has_stop")),
            )
            self._audit(
                "site_close_qty_capped",
                signal_id,
                f"local={local_qty} venue={venue_qty}",
            )

    def _execute_confirmed(self) -> list[dict[str, Any]]:
        now = self._clock()
        results: list[dict[str, Any]] = []
        for row in self._rows("confirmed"):
            if len(results) >= MAX_CLOSES_PER_TICK:
                break
            due = _parse(row.get("next_attempt_at"))
            if due is not None and due > now:
                continue
            results.append(self._close_one(row, now))
        return results

    def _close_one(self, row: dict[str, Any], now: datetime) -> dict[str, Any]:
        sid = row["signal_id"]
        why = f"status={row.get('site_status')} reason={row.get('close_reason') or '-'}"
        if not self.has_exposure(sid):
            self._write(sid, state="done", result="nothing_to_close", done_at=_iso(now))
            return {"signal_id": sid, "ok": True, "action": "nothing_to_close"}
        pos = storage.get_position(self.conn, sid) or {}
        sym = str(pos.get("symbol") or sid)
        side = str(pos.get("side") or "") or None
        if self.dry_run:
            self._write(sid, state="dry_run", result="dry_run", done_at=_iso(now))
            self._audit(AUDIT_REASON + "_dry_run", sid, why)
            lang = self._alert_lang()
            self._notify(
                tpl.render_site_close_dry_run(
                    signal_id=sid,
                    symbol=sym,
                    side=side,
                    detail=why,
                    lang=lang,
                )
            )
            return {"signal_id": sid, "ok": True, "action": "dry_run"}
        try:
            self._cap_to_venue(sid)
            result = self.manager.handle_site_close(self._stub(row), inferred=False, force=True)
        except Exception as exc:  # noqa: BLE001 - keep protection, retry later
            result = {"ok": False, "reason": str(exc), "protection_kept": True}
        if result.get("ok") and self.has_exposure(sid):
            # Reported ok but orders / position are still tracked: retry, never mark done.
            result = {"ok": False, "reason": "exposure_left_after_close"}
        if result.get("ok"):
            self._write(
                sid,
                state="done",
                result="closed",
                done_at=_iso(now),
                last_error=None,
                attempts=int(row.get("attempts") or 0) + 1,
            )
            self._audit(AUDIT_REASON, sid, why)
            lang = self._alert_lang()
            close_reason = str(row.get("close_reason") or "").strip().lower()
            if close_reason in ("be_stop", "sl", "stop", "stop_loss"):
                # Stop-exit template (neutral PnL); reason key tg_reason_be_stop / tg_reason_sl.
                reason_code = "be_stop" if close_reason == "be_stop" else "sl"
                self._notify(
                    tpl.render_position_closed(
                        signal_id=sid,
                        symbol=sym,
                        side=side,
                        reason=close_reason,
                        reason_code=reason_code,
                        pnl_usdt=None,
                        lang=lang,
                    )
                )
            else:
                self._notify(
                    tpl.render_site_close_mirrored(
                        signal_id=sid,
                        symbol=sym,
                        side=side,
                        detail=why,
                        lang=lang,
                    )
                )
            return {"signal_id": sid, "ok": True, "action": "closed"}
        attempts = int(row.get("attempts") or 0) + 1
        wait = min(RETRY_MAX_SECONDS, RETRY_BASE_SECONDS * 2 ** (attempts - 1))
        reason = str(result.get("reason") or "unknown")[:300]
        self._write(
            sid,
            attempts=attempts,
            next_attempt_at=_iso(now + timedelta(seconds=wait)),
            last_error=reason,
        )
        self._audit(AUDIT_REASON + "_retry", sid, f"{why} attempt={attempts} error={reason}")
        if attempts == 1 or attempts % 5 == 0:
            lang = self._alert_lang()
            self._notify(
                tpl.render_site_close_failed(
                    signal_id=sid,
                    symbol=sym,
                    side=side,
                    attempt=attempts,
                    wait_s=int(wait),
                    error=reason,
                    lang=lang,
                )
            )
        return {"signal_id": sid, "ok": False, "action": "retry", "wait": wait}
