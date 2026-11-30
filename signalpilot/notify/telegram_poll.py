"""Telegram long-poll loop (optional, mocked in tests; no live network required)."""

from __future__ import annotations

import logging
import os
import threading
from typing import Any

import httpx

from signalpilot.notify.telegram import TelegramNotifier

logger = logging.getLogger(__name__)

ENV_TELEGRAM_BOT_TOKEN = "SIGNALPILOT_TELEGRAM_BOT_TOKEN"


def telegram_token_from_env() -> str | None:
    val = os.environ.get(ENV_TELEGRAM_BOT_TOKEN)
    return val.strip() if val else None


class TelegramPollService:
    """Poll getUpdates and dispatch commands via :class:`TelegramNotifier`."""

    def __init__(
        self,
        *,
        token: str,
        notifier: TelegramNotifier,
        transport: httpx.BaseTransport | None = None,
        timeout_seconds: float = 20.0,
    ) -> None:
        self._notifier = notifier
        self._offset = 0
        self._client = httpx.Client(
            base_url=f"https://api.telegram.org/bot{token}",
            transport=transport,
            timeout=timeout_seconds,
        )

    def close(self) -> None:
        self._client.close()

    def poll_once(self) -> int:
        """Return number of commands handled."""
        try:
            resp = self._client.get(
                "/getUpdates",
                params={"timeout": 0, "offset": self._offset},
            )
        except httpx.HTTPError as exc:
            logger.debug("telegram poll failed: %s", exc)
            return 0
        if resp.status_code >= 300:
            return 0
        data: dict[str, Any] = resp.json()
        updates = data.get("result") or []
        handled = 0
        for upd in updates:
            upd_id = int(upd.get("update_id", 0))
            self._offset = max(self._offset, upd_id + 1)
            msg = upd.get("message") or {}
            text = msg.get("text")
            chat = msg.get("chat") or {}
            chat_id = chat.get("id")
            if not text or chat_id is None:
                continue
            try:
                cid = int(chat_id)
            except (TypeError, ValueError):
                continue
            if not self._notifier.is_allowed(cid):
                continue
            try:
                reply = self._notifier.handle_command(str(text), chat_id=cid)
            except Exception as exc:
                logger.warning("telegram command failed: %s", exc)
                reply = "command failed"
            self._notifier.send(reply, chat_id=cid)
            handled += 1
        return handled

    def start_background(
        self, stop_event: threading.Event, *, interval_seconds: float = 2.0
    ) -> threading.Thread:
        def _loop() -> None:
            while not stop_event.is_set():
                self.poll_once()
                stop_event.wait(max(0.5, interval_seconds))

        thread = threading.Thread(target=_loop, name="telegram-poll", daemon=True)
        thread.start()
        return thread