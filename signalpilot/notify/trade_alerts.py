"""Trade lifecycle Telegram alerts (optional, deduped, never raise)."""

from __future__ import annotations

import logging
from collections.abc import Callable

logger = logging.getLogger(__name__)


class TradeAlerts:
    def __init__(self, notify: Callable[[str], None] | None) -> None:
        self._notify = notify
        self._sent: set[tuple[str, str, str]] = set()

    def _send(self, kind: str, signal_id: str, text: str, *, extra: str = "") -> None:
        key = (signal_id, kind, extra)
        if key in self._sent:
            return
        self._sent.add(key)
        if self._notify is None:
            return
        try:
            self._notify(text)
        except Exception as exc:  # noqa: BLE001
            logger.warning("trade alert send failed kind=%s signal=%s: %s", kind, signal_id, exc)

    def alert(self, kind: str, signal_id: str, text: str, *, extra: str = "") -> None:
        self._send(kind, signal_id, text, extra=extra)

    def entry_filled(
        self,
        *,
        signal_id: str,
        symbol: str,
        side: str,
        qty: float,
        price: float,
    ) -> None:
        arrow = "🟢" if side == "long" else "🔴"
        text = (
            f"{arrow} Entry filled {symbol} {side} qty={qty:g} @ {price:g}\n"
            f"signal {signal_id}"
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
    ) -> None:
        px = f" @ {price:g}" if price is not None and price > 0 else ""
        text = (
            f"🎯 TP{tp_index} hit {symbol} closed={closed_qty:g} "
            f"remaining={remaining_qty:g}{px}\n"
            f"signal {signal_id}"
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
        px = f" @ {price:g}" if price is not None and price > 0 else ""
        text = f"🛑 SL hit {symbol} {side} qty={qty:g}{px}\nsignal {signal_id}"
        self._send("sl_hit", signal_id, text)

    def position_closed(
        self,
        *,
        signal_id: str,
        symbol: str,
        side: str | None,
        reason: str,
    ) -> None:
        side_s = side or "?"
        text = f"✅ Closed {symbol} {side_s} ({reason})\nsignal {signal_id}"
        self._send("position_closed", signal_id, text, extra=reason)