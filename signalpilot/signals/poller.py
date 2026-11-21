"""Polling loop for MyTraderBot open signals (library API)."""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Iterable
from datetime import UTC, datetime

from signalpilot.config import AppConfig, SignalsFilterConfig
from signalpilot.signals.client import MtbClient, MtbRateLimitError
from signalpilot.signals.events import SignalEvent, SignalEventHandler
from signalpilot.signals.filters import apply_filters
from signalpilot.signals.models import NormalizedSignal
from signalpilot.storage import db as storage

logger = logging.getLogger(__name__)


class SignalPoller:
    """Poll GET /ext/signals, dedupe via sqlite, emit internal events."""

    def __init__(
        self,
        client: MtbClient,
        conn: sqlite3.Connection,
        config: AppConfig | SignalsFilterConfig,
        *,
        on_event: SignalEventHandler | None = None,
        refresh_truncated: bool = True,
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
        self.refresh_truncated = refresh_truncated
        storage.init_schema(self.conn)

    def _emit(self, event: SignalEvent) -> None:
        if self.on_event is not None:
            self.on_event(event)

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

        prior_skip = storage.should_skip_unchanged(self.conn, signal.id, raw_hash)
        if prior_skip:
            storage.upsert_processed(
                self.conn,
                signal_id=signal.id,
                status=signal.status,
                raw_hash=raw_hash,
                skip_reason=prior_skip,
            )
            return events

        result = apply_filters(signal, self.filters, now=now)
        if not result.accepted:
            is_new, changed = storage.upsert_processed(
                self.conn,
                signal_id=signal.id,
                status=signal.status,
                raw_hash=raw_hash,
                skip_reason=result.reason,
            )
            if is_new or changed:
                event = SignalEvent(
                    kind="SignalSkipped",
                    signal=signal,
                    reason=result.reason,
                )
                events.append(event)
                self._emit(event)
            return events

        existing = storage.get_processed(self.conn, signal.id)
        is_new, content_changed = storage.upsert_processed(
            self.conn,
            signal_id=signal.id,
            status=signal.status,
            raw_hash=raw_hash,
            skip_reason=None,
        )

        if is_new or (existing and existing.skip_reason):
            event = SignalEvent(kind="SignalOpened", signal=signal)
            events.append(event)
            self._emit(event)
        elif content_changed:
            event = SignalEvent(kind="SignalUpdated", signal=signal)
            events.append(event)
            self._emit(event)
        return events

    def poll_once(
        self,
        *,
        only_open: bool = True,
        symbol: str | None = None,
        limit: int = 50,
        now: datetime | None = None,
    ) -> list[SignalEvent]:
        """One poll cycle: list open signals, process, infer disappearances."""
        events: list[SignalEvent] = []
        signals = self.client.list_signals(only_open=only_open, symbol=symbol, limit=limit)
        seen_ids = {s.id for s in signals}

        for signal in signals:
            # Open-list poll: treat unknown as open for disappearance tracking.
            # Keep documented ``partial`` as-is (still counts as open in list_open_ids).
            if only_open and signal.status == "unknown":
                signal = signal.model_copy(update={"status": "open"})
            events.extend(self.process_signal(signal, now=now))

        if only_open and self.filters.infer_close_when_missing:
            previously_open = storage.list_open_ids(self.conn)
            disappeared = previously_open - seen_ids
            for signal_id in sorted(disappeared):
                # Build a minimal signal for the event (raw unknown).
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

        return events

    def watch(
        self,
        *,
        once: bool = False,
        symbol: str | None = None,
        limit: int = 50,
        stop_after: int | None = None,
    ) -> list[SignalEvent]:
        """Poll once or until interrupted. ``stop_after`` is for tests."""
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
    return (
        f"{signal.id}  {signal.symbol or '?'}  {signal.side or '?'}  "
        f"entry={entry_s}  sl={signal.sl}  tps=[{tps}]  "
        f"status={signal.status}  strategy={signal.strategy_id or '-'}"
    )


def iter_pretty(signals: Iterable[NormalizedSignal]) -> Iterable[str]:
    for signal in signals:
        yield format_signal_line(signal)


def utc_now() -> datetime:
    return datetime.now(UTC)
