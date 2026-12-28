"""Trader heartbeat staleness alerts (telegram-worker side, deduped)."""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Any

from signalpilot.execution.trader_heartbeat import (
    STALE_SECONDS,
    heartbeat_age_seconds,
    heartbeat_path,
)
from signalpilot.gui.botctl import ENV_TRADER_UNIT, BotController
from signalpilot.gui.trader_systemd import unit_is_running
from signalpilot.notify import templates as tpl

logger = logging.getLogger(__name__)


class TraderStaleWatcher:
    def __init__(
        self,
        *,
        data_dir: Path,
        notify: Any,
        check_interval_s: float = 60.0,
        stale_after_s: float = STALE_SECONDS,
        clock: Any = time.monotonic,
    ) -> None:
        self.data_dir = Path(data_dir)
        self._notify = notify
        self.check_interval_s = max(5.0, float(check_interval_s))
        self.stale_after_s = float(stale_after_s)
        self._clock = clock
        self._last_check: float | None = None
        self._stale_alerted = False

    def tick(self) -> None:
        now = self._clock()
        if self._last_check is not None and now - self._last_check < self.check_interval_s:
            return
        self._last_check = now
        if not self._trader_expected_running():
            self._stale_alerted = False
            return
        age = heartbeat_age_seconds(heartbeat_path(self.data_dir))
        lang = self._alert_lang()
        if age is None:
            if not self._stale_alerted:
                self._send(tpl.render_trader_heartbeat_missing(lang=lang))
                self._stale_alerted = True
            return
        if age > self.stale_after_s:
            if not self._stale_alerted:
                self._send(tpl.render_trader_heartbeat_stale(age_s=int(age), lang=lang))
                self._stale_alerted = True
            return
        if self._stale_alerted:
            self._send(tpl.render_trader_heartbeat_recovered(lang=lang))
            self._stale_alerted = False

    def _alert_lang(self) -> str:
        from signalpilot.notify.telegram_lang import resolve_chat_language

        return resolve_chat_language(self.data_dir, 0)

    def _trader_expected_running(self) -> bool:
        unit = (os.environ.get(ENV_TRADER_UNIT) or "").strip()
        if unit:
            return unit_is_running(unit).running
        return BotController(self.data_dir).status().running

    def _send(self, text: str) -> None:
        if self._notify is None:
            return
        try:
            self._notify(text)
        except Exception as exc:  # noqa: BLE001
            logger.warning("trader stale notify failed: %s", exc)
