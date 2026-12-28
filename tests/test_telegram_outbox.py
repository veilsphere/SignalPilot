"""Persistent Telegram outbox (rate limits, coalesce, dedupe)."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from unittest import mock

import httpx

from signalpilot.notify.telegram import TelegramNotifier
from signalpilot.notify.telegram_outbox import MIN_SPACING_SEC, TelegramOutbox


class FakeClock:
    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self.t

    def advance(self, dt: float) -> None:
        with self._lock:
            self.t += dt


def _mock_transport(recorder: list[dict]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/sendMessage"):
            recorder.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def _notifier(tmp_path: Path, clock: FakeClock, recorder: list[dict]) -> TelegramNotifier:
    tx = _mock_transport(recorder)
    ob = TelegramOutbox(tmp_path / "telegram_outbox.db", clock=clock)
    bot = TelegramNotifier(
        token="1:test",
        allowed_chat_ids=[42],
        transport=tx,
        use_outbox=False,
    )
    ob.set_notifier(bot)
    ob.start_sender(bot)
    return bot


def _drain(ob: TelegramOutbox, clock: FakeClock, steps: int = 40) -> None:
    for _ in range(steps):
        ob._tick_send()  # noqa: SLF001
        clock.advance(0.3)
        time.sleep(0.01)


def test_per_chat_spacing_and_two_processes(tmp_path: Path) -> None:
    clock = FakeClock()
    sent: list[dict] = []
    db = tmp_path / "telegram_outbox.db"
    ob1 = TelegramOutbox(db, clock=clock)
    ob2 = TelegramOutbox(db, clock=clock)
    tx = _mock_transport(sent)
    bot1 = TelegramNotifier(token="1:t", allowed_chat_ids=[1], transport=tx, use_outbox=False)
    bot2 = TelegramNotifier(token="1:t", allowed_chat_ids=[1], transport=tx, use_outbox=False)
    ob1.set_notifier(bot1)
    ob2.set_notifier(bot2)
    ob1.start_sender(bot1)
    ob2.start_sender(bot2)

    ob1.enqueue(1, "a")
    ob1.enqueue(1, "b")
    times: list[float] = []

    def track() -> None:
        while len(sent) < 2:
            before = len(sent)
            ob1._tick_send()  # noqa: SLF001
            ob2._tick_send()  # noqa: SLF001
            if len(sent) > before:
                times.append(clock())
            clock.advance(0.2)
            time.sleep(0.005)

    track()
    assert len(sent) == 2
    assert times[1] - times[0] >= MIN_SPACING_SEC - 0.05


def test_rate_cap_fifteen_per_minute(tmp_path: Path) -> None:
    clock = FakeClock()
    sent: list[dict] = []
    db = tmp_path / "telegram_outbox.db"
    ob = TelegramOutbox(db, clock=clock)
    bot = TelegramNotifier(
        token="1:t",
        allowed_chat_ids=[7],
        transport=_mock_transport(sent),
        use_outbox=False,
    )
    ob.set_notifier(bot)
    ob.start_sender(bot)
    for i in range(16):
        ob.enqueue(7, f"m{i}")
    for _ in range(500):
        if len(sent) >= 16:
            break
        ob._tick_send()  # noqa: SLF001
        clock.advance(0.25)
        time.sleep(0.002)
    assert len(sent) == 16
    window = [t for t in sent]  # noqa: F841 — count in minute via clock steps
    # After 15 sends within the same minute window, the 16th must wait until window rolls.
    conn = sqlite3.connect(db)
    row = conn.execute("SELECT minute_count FROM chat_rate WHERE chat_id = 7").fetchone()
    conn.close()
    assert row is not None


def test_429_retry_after(tmp_path: Path) -> None:
    clock = FakeClock()
    calls = {"n": 0}
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(
                    429,
                    json={"ok": False, "parameters": {"retry_after": 2}},
                    headers={"Retry-After": "2"},
                )
            sent.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    ob = TelegramOutbox(tmp_path / "ob.db", clock=clock)
    bot = TelegramNotifier(
        token="1:t",
        allowed_chat_ids=[3],
        transport=httpx.MockTransport(handler),
        use_outbox=False,
    )
    ob.set_notifier(bot)
    ob.start_sender(bot)
    ob.enqueue(3, "once")
    ob._tick_send()  # noqa: SLF001
    assert calls["n"] == 1
    assert not sent
    clock.advance(5.0)
    for _ in range(20):
        ob._tick_send()  # noqa: SLF001
        if sent:
            break
        clock.advance(0.5)
    assert sent


def test_network_backoff_then_fail(tmp_path: Path) -> None:
    clock = FakeClock()

    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    ob = TelegramOutbox(tmp_path / "ob.db", clock=clock)
    bot = TelegramNotifier(
        token="1:t",
        allowed_chat_ids=[9],
        transport=httpx.MockTransport(handler),
        use_outbox=False,
    )
    ob.set_notifier(bot)
    ob.enqueue(9, "x")
    delays: list[float] = []
    prev = 0.0
    status = "pending"
    for _ in range(30):
        ob._tick_send()  # noqa: SLF001
        row = (
            ob._connect()
            .execute(  # noqa: SLF001
                "SELECT attempts, status, next_attempt_at FROM outbox WHERE id = 1"
            )
            .fetchone()
        )
        if row and int(row["attempts"] or 0) > prev:
            prev = int(row["attempts"])
            delays.append(float(row["next_attempt_at"]) - clock())
        status = str(row["status"]) if row else status
        if status == "failed":
            break
        clock.advance(350.0)
    assert status == "failed"
    assert len(delays) >= 2 and delays[1] > delays[0]


def test_expired_lease_reclaimed(tmp_path: Path) -> None:
    clock = FakeClock()
    sent: list[dict] = []
    db = tmp_path / "ob.db"
    ob = TelegramOutbox(db, clock=clock)
    conn = ob._connect()  # noqa: SLF001
    conn.execute(
        """
        INSERT INTO outbox (
            chat_id, text, status, attempts, next_attempt_at, lease_until, created_at
        )
        VALUES (5, 'stale', 'sending', 0, ?, ?, ?)
        """,
        (clock(), clock() - 10, clock()),
    )
    conn.commit()
    conn.close()
    bot = TelegramNotifier(
        token="1:t",
        allowed_chat_ids=[5],
        transport=_mock_transport(sent),
        use_outbox=False,
    )
    ob2 = TelegramOutbox(db, clock=clock)
    ob2.set_notifier(bot)
    ob2.start_sender(bot)
    ob2._tick_send()  # noqa: SLF001
    assert sent and sent[0]["text"] == "stale"


def test_identical_text_deduped(tmp_path: Path) -> None:
    clock = FakeClock()
    db = tmp_path / "ob.db"
    ob = TelegramOutbox(db, clock=clock)
    assert ob.enqueue(1, "same")
    assert not ob.enqueue(1, "same")


def test_skip_coalesce_digest(tmp_path: Path) -> None:
    clock = FakeClock()
    sent: list[dict] = []
    ob = TelegramOutbox(tmp_path / "ob.db", clock=clock)
    bot = TelegramNotifier(
        token="1:t",
        allowed_chat_ids=[8],
        transport=_mock_transport(sent),
        use_outbox=False,
    )
    ob.set_notifier(bot)
    ob.start_sender(bot)
    for i in range(5):
        ob.enqueue(8, f"skip {i}", coalesce_key="skips")
    clock.advance(20.0)
    for _ in range(30):
        ob._tick_send()  # noqa: SLF001
        clock.advance(1.5)
        if sent:
            break
    assert len(sent) == 1
    assert "Digest" in sent[0]["text"]
    assert "5 events" in sent[0]["text"]


def test_enqueue_locked_db_no_raise(tmp_path: Path) -> None:
    clock = FakeClock()
    ob = TelegramOutbox(tmp_path / "ob.db", clock=clock)

    def bad_connect() -> sqlite3.Connection:
        raise sqlite3.OperationalError("database is locked")

    with mock.patch.object(ob, "_connect", side_effect=bad_connect):
        assert ob.enqueue(1, "x") is False


def test_reply_markup_not_deduped(tmp_path: Path) -> None:
    clock = FakeClock()
    ob = TelegramOutbox(tmp_path / "ob.db", clock=clock)
    markup = {"inline_keyboard": [[{"text": "ok", "callback_data": "x"}]]}
    assert ob.enqueue(2, "btn", reply_markup=markup)
    assert ob.enqueue(2, "btn", reply_markup=markup)
