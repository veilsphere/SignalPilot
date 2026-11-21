"""Optional Telegram notifier.

Phase 0: stub. Phase 5 implements authz by chat id and trade event messages.
Never send API keys or .env contents.
"""

from __future__ import annotations


class TelegramNotifier:
    def __init__(
        self, *, token: str | None = None, allowed_chat_ids: list[int] | None = None
    ) -> None:
        self.token = token
        self.allowed_chat_ids = allowed_chat_ids or []

    def send(self, message: str) -> None:
        _ = message
        raise NotImplementedError("Phase 5: Telegram notifications")
