"""Trade lifecycle Telegram alerts (optional, deduped, never raise)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from signalpilot.notify import templates as tpl

logger = logging.getLogger(__name__)

_SKIP_COALESCE = "skips"


def _dedupe_storage_key(kind: str, signal_id: str, extra: str) -> str:
    return f"{kind}|{signal_id}|{extra}"


class TradeAlerts:
    def __init__(
        self,
        notify: Callable[..., None] | None,
        *,
        lang: Callable[[], str] | None = None,
        outbox: Any | None = None,
    ) -> None:
        self._notify = notify
        self._sent: set[tuple[str, str, str]] = set()
        self._lang = lang or (lambda: "en")
        self._outbox = outbox

    def _lang_code(self) -> str:
        try:
            return str(self._lang() or "en")
        except Exception:  # noqa: BLE001
            return "en"

    def _send(
        self,
        kind: str,
        signal_id: str,
        text: str,
        *,
        extra: str = "",
        coalesce_key: str | None = None,
    ) -> None:
        key = (signal_id, kind, extra)
        store_key = _dedupe_storage_key(kind, signal_id, extra)
        if self._outbox is not None and self._outbox.alert_key_seen(store_key, kind):
            return
        if key in self._sent:
            return
        self._sent.add(key)
        if self._outbox is not None:
            self._outbox.record_alert_key(store_key, kind)
        if self._notify is None:
            return
        try:
            if coalesce_key is not None:
                try:
                    self._notify(text, coalesce_key=coalesce_key)
                except TypeError:
                    self._notify(text)
            else:
                self._notify(text)
        except Exception as exc:  # noqa: BLE001
            logger.warning("trade alert send failed kind=%s signal=%s: %s", kind, signal_id, exc)

    def alert(self, kind: str, signal_id: str, text: str, *, extra: str = "") -> None:
        coalesce = _SKIP_COALESCE if kind in ("entry_skipped", "missed_signal") else None
        self._send(kind, signal_id, text, extra=extra, coalesce_key=coalesce)

    def entry_filled(
        self,
        *,
        signal_id: str,
        symbol: str,
        side: str,
        qty: float,
        price: float,
    ) -> None:
        lang = self._lang_code()
        text = tpl.render_entry_filled(
            signal_id=signal_id,
            symbol=symbol,
            side=side,
            entry=price,
            size=qty,
            notional_usd=qty * price if qty and price else None,
            lang=lang,
        )
        self._send("entry_filled", signal_id, text)

    def tp_hit(
        self,
        *,
        signal_id: str,
        symbol: str,
        tp_index: int,
        closed_qty: float,
        remaining_qty: float,
        price: float | None = None,
        side: str | None = None,
    ) -> None:
        lang = self._lang_code()
        text = tpl.render_tp_hit(
            signal_id=signal_id,
            symbol=symbol,
            side=side,
            tp_index=tp_index,
            closed_qty=closed_qty,
            remaining_qty=remaining_qty,
            price=price,
            lang=lang,
        )
        self._send("tp_hit", signal_id, text, extra=str(tp_index))

    def sl_hit(
        self,
        *,
        signal_id: str,
        symbol: str,
        side: str,
        qty: float,
        price: float | None = None,
    ) -> None:
        lang = self._lang_code()
        text = tpl.render_sl_hit(
            signal_id=signal_id,
            symbol=symbol,
            side=side,
            qty=qty,
            price=price,
            lang=lang,
        )
        self._send("sl_hit", signal_id, text)

    def sl_moved(
        self,
        *,
        signal_id: str,
        symbol: str,
        side: str,
        old_sl: float | None,
        new_sl: float,
        to_breakeven: bool = False,
    ) -> None:
        lang = self._lang_code()
        text = tpl.render_sl_moved(
            signal_id=signal_id,
            symbol=symbol,
            side=side,
            old_sl=old_sl,
            new_sl=new_sl,
            to_breakeven=to_breakeven,
            lang=lang,
        )
        self._send("sl_moved", signal_id, text, extra=f"{new_sl}")

    def position_closed(
        self,
        *,
        signal_id: str,
        symbol: str,
        side: str | None,
        reason: str,
        reason_code: str | None = None,
        pnl_usdt: float | None = None,
    ) -> None:
        lang = self._lang_code()
        text = tpl.render_position_closed(
            signal_id=signal_id,
            symbol=symbol,
            side=side,
            reason=reason,
            reason_code=reason_code or reason,
            pnl_usdt=pnl_usdt,
            lang=lang,
        )
        self._send("position_closed", signal_id, text, extra=reason)
