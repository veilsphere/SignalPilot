"""Polling loop for MyTraderBot signals (cursor pages + incremental sync)."""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

from signalpilot.config import AppConfig, SignalsFilterConfig
from signalpilot.signals import gateway as signal_gateway
from signalpilot.signals.client import MtbAuthError, MtbClient, MtbClientError, MtbRateLimitError
from signalpilot.signals.events import SignalEvent, SignalEventHandler, SignalEventKind
from signalpilot.signals.filters import FilterResult, apply_filters
from signalpilot.signals.models import NormalizedSignal, SignalListPage, sort_signals_for_processing
from signalpilot.signals.symbol_denylist import denied_symbol_reason
from signalpilot.storage import db as storage

logger = logging.getLogger(__name__)

UPDATED_SINCE_META_KEY = "signals_updated_since"
UPDATED_SINCE_OVERLAP = timedelta(minutes=2)

_FILTER_ALERT_REASONS = frozenset(
    {
        "symbol_denied",
        "strategy_denied",
        "strategy_not_allowed",
        "strategy_id_not_allowed",
        "symbol_not_allowed",
        "side_not_allowed",
        "side_unknown",
        "score_below_min",
        "site_win_rate_below_min",
        "site_trades_below_min",
        "site_profit_factor_below_min",
        "missing_sl",
        "missing_tp",
    }
)


class SignalPoller:
    """Poll GET /ext/signals, dedupe via sqlite, emit internal events.

    Uses cursor pagination and never infers a close unless the final page
    reports ``has_more=False``. After the first full open snapshot, subsequent
    cycles use inclusive ``updated_since`` + ``server_time`` for incremental sync.
    """

    def __init__(
        self,
        client: MtbClient,
        conn: sqlite3.Connection,
        config: AppConfig | SignalsFilterConfig,
        *,
        on_event: SignalEventHandler | None = None,
        trade_alerts: Any | None = None,
        refresh_truncated: bool = True,
        incremental: bool = True,
        poll_regime: bool = True,
    ) -> None:
        self.client = client
        self.app_config: AppConfig | None
        if isinstance(config, AppConfig):
            self.app_config = config
            self.filters = config.signals
        else:
            self.app_config = None
            self.filters = config
        self.conn = conn
        self.on_event = on_event
        self.trade_alerts = trade_alerts
        self.refresh_truncated = refresh_truncated
        self.incremental = incremental
        self.poll_regime = poll_regime
        storage.init_schema(self.conn)
        self._updated_since: str | None = storage.get_meta(self.conn, UPDATED_SINCE_META_KEY)
        self._seeded_open_snapshot = False

    @property
    def updated_since_watermark(self) -> str | None:
        return self._updated_since

    def _stale_revision(self, signal: NormalizedSignal) -> bool:
        if signal.revision is None:
            return False
        prev = storage.get_signal_revision(self.conn, signal.id)
        return prev is not None and int(signal.revision) < int(prev)

    def _remember_revision(self, signal: NormalizedSignal) -> None:
        if signal.revision is None:
            return
        prev = storage.get_signal_revision(self.conn, signal.id)
        if prev is None or int(signal.revision) >= int(prev):
            if storage.get_processed(self.conn, signal.id) is not None:
                storage.set_signal_revision(self.conn, signal.id, int(signal.revision))

    def _site_updated_iso(self, signal: NormalizedSignal) -> str | None:
        if signal.updated_at is None:
            return None
        dt = signal.updated_at
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat()

    def _persist_watermark_from_seen(self, signals: list[NormalizedSignal]) -> None:
        """Watermark = max(updated_at seen) − 2 minutes, persisted across restarts."""
        latest: datetime | None = None
        for signal in signals:
            if signal.updated_at is None:
                continue
            dt = signal.updated_at
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            if latest is None or dt > latest:
                latest = dt
        db_max = storage.max_site_updated_at(self.conn)
        if db_max:
            try:
                db_dt = datetime.fromisoformat(db_max)
                if db_dt.tzinfo is None:
                    db_dt = db_dt.replace(tzinfo=UTC)
                if latest is None or db_dt > latest:
                    latest = db_dt
            except ValueError:
                pass
        if latest is None:
            return
        watermark = (latest - UPDATED_SINCE_OVERLAP).astimezone(UTC).isoformat()
        self._updated_since = watermark
        storage.set_meta(self.conn, UPDATED_SINCE_META_KEY, watermark)

    def _emit(self, event: SignalEvent) -> None:
        if self.on_event is not None:
            self.on_event(event)

    def _maybe_filter_skip_alert(self, signal: NormalizedSignal, reason: str | None) -> None:
        if not reason or reason not in _FILTER_ALERT_REASONS:
            return
        if signal.channel != "live":
            return
        cfg = self.app_config
        if cfg is not None and not cfg.notifications.trade_alerts:
            return
        alerts = self.trade_alerts
        if alerts is None:
            return
        from signalpilot.notify import templates as tpl

        sym = signal.symbol or "?"
        side = signal.side or "?"
        from signalpilot.notify.telegram_lang import alert_lang_for_config

        lang = alert_lang_for_config(cfg) if cfg is not None else "en"
        text = tpl.render_entry_skipped(
            signal_id=signal.id,
            symbol=sym,
            side=side,
            reason=reason,
            reason_code=reason,
            lang=lang,
        )
        try:
            alerts.alert("entry_skipped", signal.id, text, extra=reason)
        except Exception as exc:  # noqa: BLE001
            logger.warning("poller filter alert failed signal=%s: %s", signal.id, exc)

    def _maybe_refresh(self, signal: NormalizedSignal) -> NormalizedSignal:
        if not self.refresh_truncated or not signal.looks_truncated():
            return signal
        try:
            detailed = self.client.get_signal(signal.id)
            logger.debug("Refreshed truncated signal %s via GET /ext/signals/{id}", signal.id)
            return detailed
        except Exception as exc:
            logger.warning("Failed to refresh signal %s: %s", signal.id, exc)
            return signal

    def _recheck_not_due(self, signal: NormalizedSignal, raw_hash: str) -> bool:
        """Same payload blocked by price / funds: wait for its paced re-check slot."""
        from signalpilot.execution import entry_retry

        existing = storage.get_processed(self.conn, signal.id)
        if existing is None or not existing.skip_reason:
            return False
        if entry_retry.recheck_policy(existing.skip_reason) is None:
            return False
        if existing.skipped_raw_hash != raw_hash:
            entry_retry.clear(self.conn, signal.id)  # material change: re-check now
            return False
        if entry_retry.is_due(self.conn, signal.id):
            return False
        storage.upsert_processed(
            self.conn,
            signal_id=signal.id,
            status=signal.status,
            raw_hash=raw_hash,
            skip_reason=existing.skip_reason,
            symbol=signal.symbol,
            side=signal.side,
            site_updated_at=self._site_updated_iso(signal),
        )
        return True

    def process_signal(
        self,
        signal: NormalizedSignal,
        *,
        now: datetime | None = None,
    ) -> list[SignalEvent]:
        """Run filters + dedupe for one signal; return emitted events."""
        events: list[SignalEvent] = []
        signal = self._maybe_refresh(signal)
        raw_hash = signal.raw_hash()
        site_updated = self._site_updated_iso(signal)

        if self._stale_revision(signal):
            return events

        # Terminal site statuses always emit, even after a stale-entry / risk skip.
        if signal.status in ("closed", "cancelled", "expired"):
            existing = storage.get_processed(self.conn, signal.id)
            is_new, content_changed = storage.upsert_processed(
                self.conn,
                signal_id=signal.id,
                status=signal.status,
                raw_hash=raw_hash,
                skip_reason=None,
                symbol=signal.symbol,
                side=signal.side,
                site_updated_at=site_updated,
            )
            kind: SignalEventKind
            if signal.status == "closed":
                kind = "SignalClosed"
            elif signal.status == "cancelled":
                kind = "SignalCancelled"
            else:
                kind = "SignalUpdated"
            if is_new or content_changed or (existing and existing.skip_reason):
                event = SignalEvent(kind=kind, signal=signal)
                events.append(event)
                self._emit(event)
            self._remember_revision(signal)
            return events

        if self._recheck_not_due(signal, raw_hash):
            return events

        prior_skip = storage.should_skip_unchanged(self.conn, signal.id, raw_hash)
        if prior_skip:
            from signalpilot.execution.follow_api import (
                follow_api_enabled,
                should_recheck_skip_under_follow_api,
            )

            follow = follow_api_enabled(self.app_config or self.filters)
            if not (follow and should_recheck_skip_under_follow_api(prior_skip)):
                storage.upsert_processed(
                    self.conn,
                    signal_id=signal.id,
                    status=signal.status,
                    raw_hash=raw_hash,
                    skip_reason=prior_skip,
                    symbol=signal.symbol,
                    side=signal.side,
                    site_updated_at=site_updated,
                )
                return events

        op_mode = self.app_config.mode if self.app_config is not None else None
        result = apply_filters(signal, self.filters, now=now, operator_mode=op_mode)
        # Operator denylist still applies if other filters were bypassed (follow-API).
        if result.accepted:
            deny_reason = denied_symbol_reason(signal.symbol, self.filters.symbol_deny)
            if deny_reason:
                result = FilterResult(False, deny_reason)
        if not result.accepted:
            is_new, changed = storage.upsert_processed(
                self.conn,
                signal_id=signal.id,
                status=signal.status,
                raw_hash=raw_hash,
                skip_reason=result.reason,
                symbol=signal.symbol,
                side=signal.side,
                site_updated_at=site_updated,
            )
            if is_new or changed:
                event = SignalEvent(
                    kind="SignalSkipped",
                    signal=signal,
                    reason=result.reason,
                )
                events.append(event)
                self._emit(event)
                from signalpilot.operator_audit import append_operator_audit

                append_operator_audit(
                    self.conn,
                    action="signal_skipped",
                    category="trading",
                    actor="worker",
                    source="poller",
                    detail=f"{signal.id} {signal.symbol or ''}".strip(),
                    reason=result.reason,
                )
                self._maybe_filter_skip_alert(signal, result.reason)
            self._remember_revision(signal)
            return events

        local_pos = storage.get_position(self.conn, signal.id)
        existing = storage.get_processed(self.conn, signal.id)
        locally_done = (existing is not None and existing.locally_closed) or (
            local_pos is not None and not storage.is_position_open(local_pos)
        )
        if locally_done:
            # Already closed locally; site may still list this id as open.
            # Keep site_status truthful; do not re-enter or bump the feed.
            if existing is None or not existing.locally_closed:
                storage.mark_signal_locally_closed(self.conn, signal.id)
            storage.upsert_processed(
                self.conn,
                signal_id=signal.id,
                status=signal.status,
                raw_hash=raw_hash,
                symbol=signal.symbol,
                side=signal.side,
                site_updated_at=site_updated,
            )
            self._remember_revision(signal)
            return events

        is_new, content_changed = storage.upsert_processed(
            self.conn,
            signal_id=signal.id,
            status=signal.status,
            raw_hash=raw_hash,
            skip_reason=None,
            symbol=signal.symbol,
            side=signal.side,
            site_updated_at=site_updated,
            # Same-payload follow-API recheck must drop the sticky skip,
            # otherwise the next cycle would treat the accepted row as skipped.
            clear_skip=True,
        )
        from signalpilot.execution.entry_expiry import persist_signal_deadline

        persist_signal_deadline(self.conn, signal)

        if is_new or (existing and existing.skip_reason):
            signal_gateway.enqueue_signal(
                self.conn,
                signal,
                priority=signal.rank if signal.rank is not None else 0,
            )
            event = SignalEvent(kind="SignalOpened", signal=signal)
            events.append(event)
            self._emit(event)
        elif content_changed:
            event = SignalEvent(kind="SignalUpdated", signal=signal)
            events.append(event)
            self._emit(event)
        self._remember_revision(signal)
        return events

    def _fetch_pages(
        self,
        *,
        only_open: bool,
        symbol: str | None,
        limit: int,
        updated_since: str | None,
    ) -> tuple[list[NormalizedSignal], bool, str | None]:
        """Return (signals, completed_without_more, last_server_time)."""
        market_type = None
        if self.app_config is not None:
            market_type = str(getattr(self.app_config.exchange, "market_type", "") or "") or None
        pages = self.client.iter_signal_pages(
            only_open=only_open,
            symbol=symbol,
            limit=limit,
            updated_since=updated_since,
            market_type=market_type,
        )
        if not pages:
            return [], True, None

        by_id: dict[str, NormalizedSignal] = {}
        order: list[str] = []
        server_time: str | None = None
        for page in pages:
            if page.server_time:
                server_time = page.server_time
            for signal in page.items:
                # Inclusive updated_since can re-deliver the watermark boundary.
                prev = by_id.get(signal.id)
                if prev is None:
                    by_id[signal.id] = signal
                    order.append(signal.id)
                    continue
                prev_rev = prev.revision if prev.revision is not None else -1
                new_rev = signal.revision if signal.revision is not None else -1
                if new_rev > prev_rev:
                    by_id[signal.id] = signal
                elif new_rev == prev_rev:
                    prev_ts = prev.updated_at
                    new_ts = signal.updated_at
                    if new_ts is not None and (prev_ts is None or new_ts >= prev_ts):
                        by_id[signal.id] = signal
        signals = [by_id[sid] for sid in order]

        last: SignalListPage = pages[-1]
        completed = not last.has_more
        if last.has_more and not last.next_cursor:
            completed = False
        return signals, completed, server_time

    def _held_signal_ids(self) -> set[str]:
        held: set[str] = set()
        for pos in storage.list_open_positions(self.conn):
            sid = str(pos.get("signal_id") or "")
            if sid:
                held.add(sid)
        for order in storage.list_open_orders(self.conn):
            sid = str(order.get("signal_id") or "")
            if not sid:
                continue
            leg = str(order.get("leg") or "").lower()
            if leg == "entry" or leg.startswith("entry"):
                held.add(sid)
        return held

    def _stale_seconds(self) -> float:
        rc = getattr(self.app_config, "reconciler", None) if self.app_config else None
        return float(getattr(rc, "stale_signal_seconds", 600) or 600)

    def _refresh_stale_held(
        self,
        *,
        seen_ids: set[str],
        now: datetime | None,
        seed_open_only: bool,
    ) -> list[SignalEvent]:
        """GET /ext/signals/{id} for held rows missing from open list / update stream."""
        if not self.filters.infer_close_when_missing:
            return []
        events: list[SignalEvent] = []
        held = self._held_signal_ids()
        if not held:
            return events
        now_dt = now or datetime.now(UTC)
        stale_s = self._stale_seconds()
        for signal_id in sorted(held):
            if signal_id in seen_ids:
                continue
            row = storage.get_processed(self.conn, signal_id)
            if row is not None and row.site_updated_at:
                try:
                    last = datetime.fromisoformat(row.site_updated_at)
                    if last.tzinfo is None:
                        last = last.replace(tzinfo=UTC)
                    age = (now_dt - last.astimezone(UTC)).total_seconds()
                    if not seed_open_only and age < stale_s:
                        continue
                except ValueError:
                    pass
            elif not seed_open_only:
                # Never seen in the update stream: still verify when held.
                pass
            try:
                detailed = self.client.get_signal(signal_id)
            except Exception as exc:  # noqa: BLE001
                from signalpilot.execution import mtb_lookup as ml

                status_code = getattr(exc, "status_code", None)
                try:
                    code_i = int(status_code) if status_code is not None else None
                except (TypeError, ValueError):
                    code_i = None
                kind = ml.lookup_error_kind(exc)
                cfg = self.app_config
                alert_checks = int(
                    getattr(
                        getattr(cfg, "reconciler", None),
                        "persistent_404_alert_checks",
                        3,
                    )
                    or 3
                )
                notify = None
                held_sid = signal_id
                alerts = self.trade_alerts
                if alerts is not None:

                    def _notify(
                        text: str,
                        *,
                        _sid: str = held_sid,
                        _alerts: Any = alerts,
                    ) -> None:
                        _alerts.alert("signal_unreachable", _sid, text, extra="404")

                    notify = _notify
                ml.record_lookup_failure(
                    self.conn,
                    held_sid,
                    status_code=code_i,
                    held=True,
                    alert_checks=alert_checks,
                    min_span_seconds=15 * 60,
                    notify=notify,
                    lang=str(
                        getattr(alerts, "_lang_code", lambda: "en")()
                        if alerts is not None
                        else "en"
                    ),
                    error=str(exc),
                    kind=kind,
                )
                logger.warning("stale held GET failed signal=%s: %s", signal_id, exc)
                continue
            from signalpilot.execution import mtb_lookup as ml

            ml.record_lookup_success(self.conn, signal_id)
            events.extend(self.process_signal(detailed, now=now))
        return events

    def poll_once(
        self,
        *,
        only_open: bool = True,
        symbol: str | None = None,
        limit: int = 50,
        now: datetime | None = None,
    ) -> list[SignalEvent]:
        """One poll cycle: paginate, process, verify stale held via GET-by-id.

        First cycle after restart (no watermark): optional ``only_open`` snapshot to
        seed the open set — never infer closes from absence. Later cycles use
        ``updated_since = max(site updated_at) − 2m`` with ``only_open=False``.
        Inclusive overlap re-deliveries are deduped by id / meaningful hash.
        """
        events: list[SignalEvent] = []
        watermark = self._updated_since if self.incremental else None
        seed_open_only = watermark is None and only_open
        fetch_only_open = seed_open_only

        signals, completed, _server_time = self._fetch_pages(
            only_open=fetch_only_open,
            symbol=symbol,
            limit=limit,
            updated_since=None if seed_open_only else watermark,
        )
        seen_ids = {s.id for s in signals}

        for signal in sort_signals_for_processing(signals):
            # Open-list poll: treat unknown as open for tracking.
            if fetch_only_open and signal.status == "unknown":
                signal = signal.model_copy(update={"status": "open"})
            events.extend(self.process_signal(signal, now=now))

        if seed_open_only:
            self._seeded_open_snapshot = True
            if not completed:
                logger.warning(
                    "Open-list seed pagination incomplete (has_more still true); "
                    "not treating missing ids as stale yet"
                )
            else:
                # Held signals missing from the seed open list → GET-by-id (never infer).
                events.extend(
                    self._refresh_stale_held(
                        seen_ids=seen_ids, now=now, seed_open_only=True
                    )
                )
        elif self.incremental:
            events.extend(
                self._refresh_stale_held(
                    seen_ids=seen_ids, now=now, seed_open_only=False
                )
            )

        if self.incremental and completed:
            self._persist_watermark_from_seen(signals)

        if self.poll_regime:
            try:
                from signalpilot.regime.mtb_feed import poll_mtb_regime

                poll_mtb_regime(self.conn, self.client)
            except Exception as exc:
                logger.debug("regime poll skipped: %s", exc)

        return events

    def watch(
        self,
        *,
        once: bool = False,
        symbol: str | None = None,
        limit: int = 50,
        stop_after: int | None = None,
        on_tick: Callable[[], Any] | None = None,
    ) -> list[SignalEvent]:
        """Poll once or until interrupted. ``stop_after`` is for tests.

        ``on_tick`` runs after every cycle on this thread (no extra threads, no
        shared sqlite connection across threads); its errors are logged only.
        """
        interval = max(5, self.filters.poll_interval_seconds)
        all_events: list[SignalEvent] = []
        cycles = 0
        while True:
            try:
                batch = self.poll_once(only_open=True, symbol=symbol, limit=limit)
                all_events.extend(batch)
            except MtbRateLimitError as exc:
                wait = exc.retry_after if exc.retry_after is not None else interval
                logger.warning("Rate limited during poll; sleeping %.1fs", wait)
                time.sleep(wait)
            except MtbAuthError:
                raise
            except MtbClientError as exc:
                logger.warning("MTB poll error (transient); sleeping %.1fs: %s", interval, exc)
                time.sleep(interval)
            if on_tick is not None:
                try:
                    on_tick()
                except Exception:  # noqa: BLE001
                    logger.exception("poll on_tick failed")
            cycles += 1
            if once or (stop_after is not None and cycles >= stop_after):
                break
            time.sleep(interval)
        return all_events


def collect_events(
    handler_list: list[SignalEvent],
) -> SignalEventHandler:
    def _handler(event: SignalEvent) -> None:
        handler_list.append(event)

    return _handler


def format_signal_line(signal: NormalizedSignal) -> str:
    tps = ",".join(str(tp.price) for tp in signal.tps) if signal.tps else "-"
    entry_s: str
    if signal.entry is not None:
        entry_s = str(signal.entry)
    elif signal.entry_zone is not None:
        entry_s = f"{signal.entry_zone.low}-{signal.entry_zone.high}"
    else:
        entry_s = "-"
    channel = signal.channel or "-"
    return (
        f"{signal.id}  {signal.symbol or '?'}  {signal.side or '?'}  "
        f"entry={entry_s}  sl={signal.sl}  tps=[{tps}]  "
        f"status={signal.status}  channel={channel}  "
        f"strategy={signal.strategy_id or '-'} ({signal.strategy_name or '-'})"
    )


def iter_pretty(signals: Iterable[NormalizedSignal]) -> Iterable[str]:
    for signal in signals:
        yield format_signal_line(signal)


def utc_now() -> datetime:
    return datetime.now(UTC)
