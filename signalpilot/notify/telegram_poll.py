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
ENV_TELEGRAM_POLL_OWNER = "SIGNALPILOT_TELEGRAM_POLL_OWNER"
LONG_POLL_TIMEOUT_SEC = 25


def telegram_token_from_env() -> str | None:
    val = os.environ.get(ENV_TELEGRAM_BOT_TOKEN)
    return val.strip() if val else None


def telegram_poll_owner() -> str:
    return (os.environ.get(ENV_TELEGRAM_POLL_OWNER) or "").strip().lower()


def telegram_poll_owned_by_gui() -> bool:
    return telegram_poll_owner() == "gui"


def telegram_poll_owned_by_worker() -> bool:
    return telegram_poll_owner() in ("worker", "telegram")


def telegram_poll_blocks_cli() -> bool:
    return telegram_poll_owner() in ("gui", "worker", "telegram")


class TelegramPollService:
    """Poll getUpdates and dispatch commands via :class:`TelegramNotifier`."""

    def __init__(
        self,
        *,
        token: str,
        notifier: TelegramNotifier,
        transport: httpx.BaseTransport | None = None,
        timeout_seconds: float = 30.0,
        interval_seconds: float = 2.0,
        long_poll: bool = False,
    ) -> None:
        self._notifier = notifier
        self._offset = 0
        self._interval = interval_seconds
        self._long_poll = long_poll
        self._client = httpx.Client(
            base_url=f"https://api.telegram.org/bot{token}",
            transport=transport,
            timeout=timeout_seconds,
        )

    def close(self) -> None:
        self._client.close()

    def poll_once(self) -> int:
        """Return number of updates handled."""
        poll_timeout = LONG_POLL_TIMEOUT_SEC if self._long_poll else 0
        try:
            resp = self._client.get(
                "/getUpdates",
                params={"timeout": poll_timeout, "offset": self._offset},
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
            if upd.get("callback_query"):
                handled += self._handle_callback(upd["callback_query"])
                continue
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
                reply = None
            if reply and reply.text:
                self._notifier.send_response(reply, chat_id=cid)
            handled += 1
        return handled

    def _handle_callback(self, cq: dict[str, Any]) -> int:
        data = str(cq.get("data") or "")
        msg = cq.get("message") or {}
        chat = msg.get("chat") or cq.get("from") or {}
        chat_id = chat.get("id")
        if chat_id is None:
            return 0
        try:
            cid = int(chat_id)
        except (TypeError, ValueError):
            return 0
        if not self._notifier.is_allowed(cid):
            return 0
        cq_id = cq.get("id")
        try:
            response = self._notifier.handle_callback(data, chat_id=cid)
        except Exception as exc:
            logger.warning("telegram callback failed: %s", exc)
            return 0
        if cq_id is not None:
            try:
                self._client.post(
                    "/answerCallbackQuery",
                    json={"callback_query_id": cq_id},
                )
            except httpx.HTTPError:
                pass
        if response.text:
            self._notifier.send_response(response, chat_id=cid)
        return 1

    def start_background(
        self, stop_event: threading.Event, *, interval_seconds: float | None = None
    ) -> threading.Thread:
        wait = max(0.5, interval_seconds if interval_seconds is not None else self._interval)

        def _loop() -> None:
            while not stop_event.is_set():
                self.poll_once()
                if self._long_poll:
                    if stop_event.wait(0.05):
                        break
                elif stop_event.wait(wait):
                    break

        thread = threading.Thread(target=_loop, name="telegram-poll", daemon=True)
        thread.start()
        return thread
