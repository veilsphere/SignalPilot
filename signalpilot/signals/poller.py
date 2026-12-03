"""Polling loop for MyTraderBot signals (cursor pages + incremental sync)."""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable, Iterable
from typing import Any
from datetime import UTC, datetime

from signalpilot.config import AppConfig, SignalsFilterConfig
from signalpilot.signals.client import MtbAuthError, MtbClient, MtbClientError, MtbRateLimitError
from signalpilot.signals.events import SignalEvent, SignalEventHandler, SignalEventKind
from signalpilot.signals.filters import FilterResult, apply_filters
from signalpilot.signals.models import NormalizedSignal, SignalListPage, sort_signals_for_processing
from signalpilot.signals.symbol_denylist import denied_symbol_reason
from signalpilot.signals import gateway as signal_gateway
from signalpilot.storage import db as storage

logger = logging.getLogger(__name__)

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
        self._updated_since: str | None = None
        storage.init_schema(self.conn)

    @property
    def updated_since_watermark(self) -> str | None:
        return self._updated_since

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

        if signal.status not in ("closed", "cancelled", "expired") and self._recheck_not_due(
            signal, raw_hash
        ):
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
                )
                return events

        # Closed / cancelled / expired rows skip open-trade filters but still emit updates.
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
            return events

        local_pos = storage.get_position(self.conn, signal.id)
        if local_pos is not None and not storage.is_position_open(local_pos):
            # Already closed locally; the site may still list this id as open.
            # Do not re-enter it or bump it to the top of the feed.
            storage.upsert_processed(
                self.conn,
                signal_id=signal.id,
                status="closed",
                raw_hash=raw_hash,
                symbol=signal.symbol,
                side=signal.side,
            )
            return events

        existing = storage.get_processed(self.conn, signal.id)
        is_new, content_changed = storage.upsert_processed(
            self.conn,
            signal_id=signal.id,
            status=signal.status,
            raw_hash=raw_hash,
            skip_reason=None,
            symbol=signal.symbol,
            side=signal.side,
            # Same-payload follow-API recheck must drop the sticky skip,
            # otherwise the next cycle would treat the accepted row as skipped.
            clear_skip=True,
        )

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
        pages = self.client.iter_signal_pages(
            only_open=only_open,
            symbol=symbol,
            limit=limit,
            updated_since=updated_since,
        )
        if not pages:
            return [], True, None

        signals: list[NormalizedSignal] = []
        seen: set[str] = set()
        server_time: str | None = None
        for page in pages:
            if page.server_time:
                server_time = page.server_time
            for signal in page.items:
                # Inclusive updated_since can re-deliver the watermark boundary.
                if signal.id in seen:
                    continue
                seen.add(signal.id)
                signals.append(signal)

        last: SignalListPage = pages[-1]
        completed = not last.has_more
        if last.has_more and not last.next_cursor:
            completed = False
        return signals, completed, server_time

    def poll_once(
        self,
        *,
        only_open: bool = True,
        symbol: str | None = None,
        limit: int = 50,
        now: datetime | None = None,
    ) -> list[SignalEvent]:
        """One poll cycle: paginate, process, optionally infer disappearances.

        First cycle (no watermark): full ``only_open`` snapshot when ``only_open``.
        Later cycles with ``incremental``: ``updated_since=server_time`` watermark and
        ``only_open=False`` so closes/cancels arrive explicitly. Inclusive watermark
        duplicates are deduped by id/hash.
        """
        events: list[SignalEvent] = []
        watermark = self._updated_since if self.incremental else None
        # After a watermark exists, pull the update stream (includes closed/cancelled).
        fetch_only_open = only_open if watermark is None else False

        signals, completed, server_time = self._fetch_pages(
            only_open=fetch_only_open,
            symbol=symbol,
            limit=limit,
            updated_since=watermark,
        )
        seen_ids = {s.id for s in signals}

        for signal in sort_signals_for_processing(signals):
            # Open-list poll: treat unknown as open for disappearance tracking.
            # Keep documented ``partial`` as-is (still counts as open in list_open_ids).
            if fetch_only_open and signal.status == "unknown":
                signal = signal.model_copy(update={"status": "open"})
            events.extend(self.process_signal(signal, now=now))

        # Never infer a close on an incomplete cursor walk.
        if (
            fetch_only_open
            and completed
            and self.filters.infer_close_when_missing
        ):
            previously_open = storage.list_open_ids(self.conn)
            disappeared = previously_open - seen_ids
            for signal_id in sorted(disappeared):
                stub = NormalizedSignal(
                    id=signal_id,
                    status="closed",
                    raw={"id": signal_id, "status": "closed", "inferred_close": True},
                )
                storage.mark_inferred_closed(self.conn, signal_id)
                event = SignalEvent(
                    kind="SignalDisappearedFromOpenList",
                    signal=stub,
                    inferred=True,
                    reason="inferred_missing_from_open_list",
                )
                events.append(event)
                self._emit(event)
                logger.info(
                    "Inferred close for signal %s "
                    "(missing from open list; not an explicit site close)",
                    signal_id,
                )
        elif fetch_only_open and not completed:
            logger.warning(
                "Skipping inferred closes: open-list pagination incomplete (has_more still true)"
            )

        if server_time and self.incremental:
            self._updated_since = server_time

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
