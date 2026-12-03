"""Persistent cross-process Telegram send queue (SQLite)."""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from signalpilot.notify import templates as tpl
from signalpilot.notify.telegram_lang import resolve_chat_language
from signalpilot.notify.templates import strip_html

if TYPE_CHECKING:
    from signalpilot.notify.telegram import TelegramNotifier

logger = logging.getLogger(__name__)

MIN_SPACING_SEC = 1.1
MAX_PER_MINUTE = 15
COALESCE_DELAY_SEC = 15.0
DEDUPE_WINDOW_SEC = 600.0
LEASE_SEC = 60.0
PRUNE_AFTER_SEC = 3 * 86400.0
LOOP_INTERVAL_SEC = 0.25
DIGEST_CHAR_CAP = 3500
MAX_ATTEMPTS = 10
ALERT_INFO_TTL_SEC = 86400.0
_ALERT_FOREVER_KINDS = frozenset(
    {"entry_filled", "tp_hit", "sl_hit", "position_closed"}
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    text TEXT NOT NULL,
    parse_mode TEXT,
    reply_markup_json TEXT,
    dedupe_key TEXT,
    coalesce_key TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL,
    lease_until REAL,
    created_at REAL NOT NULL,
    sent_at REAL,
    last_error TEXT,
    html_retry INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_outbox_send ON outbox(status, next_attempt_at, chat_id);
CREATE TABLE IF NOT EXISTS chat_rate (
    chat_id INTEGER PRIMARY KEY,
    last_sent_at REAL NOT NULL DEFAULT 0,
    minute_window_start REAL NOT NULL DEFAULT 0,
    minute_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS alert_keys (
    key TEXT PRIMARY KEY,
    sent_at REAL NOT NULL
);
"""


def outbox_db_path(data_dir: Path) -> Path:
    return Path(data_dir) / "telegram_outbox.db"


def _now(clock: Callable[[], float]) -> float:
    return float(clock())


class TelegramOutbox:
    def __init__(
        self,
        db_path: Path,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self._clock = clock or time.time
        self._local = threading.local()
        self._sender_lock = threading.Lock()
        self._sender_started = False
        self._sender_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._notifier: TelegramNotifier | None = None
        self._prune_counter = 0
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        try:
            conn.executescript(_SCHEMA)
            conn.commit()
        finally:
            conn.close()
            self._local.conn = None

    def _connect(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(
                str(self.db_path),
                timeout=2.0,
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=2000")
            self._local.conn = conn
        return conn

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
            self._local.conn = None

    def enqueue(
        self,
        chat_id: int,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
        dedupe_key: str | None = None,
        coalesce_key: str | None = None,
        parse_mode: str = "HTML",
        allow_dedupe: bool = True,
    ) -> bool:
        now = _now(self._clock)
        markup_json = json.dumps(reply_markup) if reply_markup else None
        key = dedupe_key
        if allow_dedupe and not reply_markup:
            if key is None:
                key = hashlib.sha256(text.encode()).hexdigest()[:32]
        elif reply_markup:
            key = None
            allow_dedupe = False

        try:
            conn = self._connect()
            if allow_dedupe and key:
                row = conn.execute(
                    """
                    SELECT id FROM outbox
                    WHERE chat_id = ? AND dedupe_key = ? AND created_at > ?
                    LIMIT 1
                    """,
                    (chat_id, key, now - DEDUPE_WINDOW_SEC),
                ).fetchone()
                if row is not None:
                    return False
            next_at = now + COALESCE_DELAY_SEC if coalesce_key else now
            conn.execute(
                """
                INSERT INTO outbox (
                    chat_id, text, parse_mode, reply_markup_json,
                    dedupe_key, coalesce_key, status, attempts,
                    next_attempt_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?)
                """,
                (
                    int(chat_id),
                    text,
                    parse_mode,
                    markup_json,
                    key,
                    coalesce_key,
                    next_at,
                    now,
                ),
            )
            conn.commit()
            self._ensure_sender_lazy()
            return True
        except sqlite3.Error as exc:
            logger.warning("telegram outbox enqueue failed chat=%s: %s", chat_id, exc)
            return False

    def start_sender(self, notifier: TelegramNotifier) -> None:
        with self._sender_lock:
            self._notifier = notifier
            if self._sender_started:
                return
            self._stop.clear()
            self._sender_thread = threading.Thread(
                target=self._sender_loop,
                name="telegram-outbox",
                daemon=True,
            )
            self._sender_thread.start()
            self._sender_started = True

    def stop_sender(self) -> None:
        self._stop.set()
        t = self._sender_thread
        if t is not None and t.is_alive():
            t.join(timeout=3.0)

    def _ensure_sender_lazy(self) -> None:
        if self._notifier is not None and not self._sender_started:
            self.start_sender(self._notifier)

    def set_notifier(self, notifier: TelegramNotifier) -> None:
        self._notifier = notifier

    def _sender_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._tick_send()
            except Exception:  # noqa: BLE001
                logger.exception("telegram outbox sender tick failed")
            self._stop.wait(LOOP_INTERVAL_SEC)

    def _maybe_prune(self, conn: sqlite3.Connection, now: float) -> None:
        self._prune_counter += 1
        if self._prune_counter % 200 != 0:
            return
        cutoff = now - PRUNE_AFTER_SEC
        conn.execute(
            "DELETE FROM outbox WHERE status IN ('sent', 'failed') "
            "AND COALESCE(sent_at, created_at) < ?",
            (cutoff,),
        )
        info_cutoff = now - ALERT_INFO_TTL_SEC
        conn.execute("DELETE FROM alert_keys WHERE sent_at < ?", (info_cutoff,))

    def _rate_allows(self, conn: sqlite3.Connection, chat_id: int, now: float) -> bool:
        row = conn.execute(
            "SELECT last_sent_at, minute_window_start, minute_count "
            "FROM chat_rate WHERE chat_id = ?",
            (chat_id,),
        ).fetchone()
        if row is None:
            return True
        last = float(row["last_sent_at"] or 0)
        if now - last < MIN_SPACING_SEC:
            return False
        win_start = float(row["minute_window_start"] or 0)
        count = int(row["minute_count"] or 0)
        if now - win_start >= 60.0:
            return True
        return count < MAX_PER_MINUTE

    def _reserve_rate(self, conn: sqlite3.Connection, chat_id: int, now: float) -> None:
        row = conn.execute(
            "SELECT minute_window_start, minute_count FROM chat_rate WHERE chat_id = ?",
            (chat_id,),
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO chat_rate (chat_id, last_sent_at, minute_window_start, minute_count) "
                "VALUES (?, ?, ?, 1)",
                (chat_id, now, now),
            )
            return
        win = float(row["minute_window_start"] or 0)
        count = int(row["minute_count"] or 0)
        if now - win >= 60.0:
            win = now
            count = 1
        else:
            count += 1
        conn.execute(
            "UPDATE chat_rate SET last_sent_at = ?, minute_window_start = ?, "
            "minute_count = ? WHERE chat_id = ?",
            (now, win, count, chat_id),
        )

    def _push_rate_back(self, conn: sqlite3.Connection, chat_id: int, delay: float) -> None:
        row = conn.execute(
            "SELECT last_sent_at FROM chat_rate WHERE chat_id = ?", (chat_id,)
        ).fetchone()
        until = _now(self._clock) + delay
        last = until if row is None else max(float(row["last_sent_at"] or 0), until)
        if row is None:
            conn.execute(
                "INSERT INTO chat_rate (chat_id, last_sent_at, minute_window_start, minute_count) "
                "VALUES (?, ?, ?, 0)",
                (chat_id, last, _now(self._clock)),
            )
        else:
            conn.execute("UPDATE chat_rate SET last_sent_at = ? WHERE chat_id = ?", (last, chat_id))

    def _claim_batch(self, conn: sqlite3.Connection, now: float) -> list[sqlite3.Row]:
        conn.execute("BEGIN IMMEDIATE")
        try:
            self._maybe_prune(conn, now)
            due = conn.execute(
                """
                SELECT * FROM outbox
                WHERE (status = 'pending' AND next_attempt_at <= ?)
                   OR (status = 'sending' AND (lease_until IS NULL OR lease_until < ?))
                ORDER BY next_attempt_at ASC, id ASC
                LIMIT 80
                """,
                (now, now),
            ).fetchall()
            for row in due:
                chat_id = int(row["chat_id"])
                if not self._rate_allows(conn, chat_id, now):
                    continue
                lease = now + LEASE_SEC
                conn.execute(
                    "UPDATE outbox SET status = 'sending', lease_until = ? WHERE id = ?",
                    (lease, row["id"]),
                )
                self._reserve_rate(conn, chat_id, now)
                ids = [int(row["id"])]
                texts = [str(row["text"])]
                parse_mode = row["parse_mode"]
                markup_json = row["reply_markup_json"]
                html_retry = int(row["html_retry"] or 0)
                coalesce = row["coalesce_key"]
                if coalesce:
                    extras = conn.execute(
                        """
                        SELECT id, text FROM outbox
                        WHERE chat_id = ? AND coalesce_key = ? AND status = 'pending'
                          AND next_attempt_at <= ? AND id != ?
                        ORDER BY id ASC
                        """,
                        (chat_id, coalesce, now, row["id"]),
                    ).fetchall()
                    for ex in extras:
                        conn.execute(
                            "UPDATE outbox SET status = 'sending', lease_until = ? WHERE id = ?",
                            (lease, ex["id"]),
                        )
                        ids.append(int(ex["id"]))
                        texts.append(str(ex["text"]))
                conn.commit()
                combined: dict[str, Any] = {
                    "ids": ids,
                    "chat_id": chat_id,
                    "texts": texts,
                    "parse_mode": parse_mode,
                    "reply_markup_json": markup_json,
                    "html_retry": html_retry,
                    "coalesce_key": coalesce,
                }
                return [combined]  # type: ignore[list-item]
            conn.rollback()
            return []
        except sqlite3.Error:
            conn.rollback()
            raise

    def entry_skipped_alert_sent(self, signal_id: str) -> bool:
        """True when any entry_skipped alert was persisted for this signal."""
        prefix = f"entry_skipped|{signal_id}|"
        try:
            conn = self._connect()
            row = conn.execute(
                "SELECT 1 FROM alert_keys WHERE key LIKE ? LIMIT 1",
                (f"{prefix}%",),
            ).fetchone()
            return row is not None
        except sqlite3.Error as exc:
            logger.warning("entry_skipped alert lookup failed: %s", exc)
            return False

    def alert_key_seen(self, key: str, kind: str) -> bool:
        now = _now(self._clock)
        try:
            conn = self._connect()
            row = conn.execute(
                "SELECT sent_at FROM alert_keys WHERE key = ?", (key,)
            ).fetchone()
            if row is None:
                return False
            if kind in _ALERT_FOREVER_KINDS:
                return True
            sent_at = float(row["sent_at"] or 0)
            if now - sent_at > ALERT_INFO_TTL_SEC:
                conn.execute("DELETE FROM alert_keys WHERE key = ?", (key,))
                conn.commit()
                return False
            return True
        except sqlite3.Error as exc:
            logger.warning("alert_keys lookup failed: %s", exc)
            return False

    def record_alert_key(self, key: str, kind: str) -> None:
        now = _now(self._clock)
        try:
            conn = self._connect()
            conn.execute(
                "INSERT OR REPLACE INTO alert_keys (key, sent_at) VALUES (?, ?)",
                (key, now),
            )
            conn.commit()
        except sqlite3.Error as exc:
            logger.warning("alert_keys insert failed: %s", exc)

    def _build_payload(
        self, batch: dict[str, Any]
    ) -> tuple[str, str | None, dict[str, Any] | None]:
        texts: list[str] = batch["texts"]
        coalesce = batch.get("coalesce_key")
        parse_mode = batch.get("parse_mode")
        markup_json = batch.get("reply_markup_json")
        reply_markup = json.loads(markup_json) if markup_json else None
        chat_id = int(batch.get("chat_id") or 0)
        lang = resolve_chat_language(self.db_path.parent, chat_id)
        if coalesce and len(texts) > 1:
            header = tpl.render_digest_header(count=len(texts), lang=lang)
            lines = [header]
            for piece in texts:
                line = strip_html(piece) if parse_mode == "HTML" else piece
                lines.append(line)
            body = "\n".join(lines)
            if len(body) > DIGEST_CHAR_CAP:
                kept: list[str] = [header]
                n = 0
                for piece in texts:
                    line = strip_html(piece) if parse_mode == "HTML" else piece
                    candidate = "\n".join(kept + [line])
                    if len(candidate) > DIGEST_CHAR_CAP - 40:
                        break
                    kept.append(line)
                    n += 1
                extra = len(texts) - n
                if extra > 0:
                    kept.append(f"… {tpl.render_digest_more_extra(extra=extra, lang=lang)}")
                body = "\n".join(kept)
            return body, "HTML", None
        text = texts[0]
        return text, str(parse_mode) if parse_mode else None, reply_markup

    def _tick_send(self) -> None:
        notifier = self._notifier
        if notifier is None:
            return
        now = _now(self._clock)
        conn = self._connect()
        batches = self._claim_batch(conn, now)
        if not batches:
            return
        batch = batches[0]
        ids: list[int] = batch["ids"]
        chat_id = int(batch["chat_id"])
        batch["chat_id"] = chat_id
        text, parse_mode, reply_markup = self._build_payload(batch)
        html_retry = int(batch.get("html_retry") or 0)
        result = notifier._deliver_send_message(  # noqa: SLF001
            chat_id=chat_id,
            text=text,
            parse_mode=parse_mode,
            reply_markup=reply_markup,
        )
        conn = self._connect()
        if result.get("ok"):
            sent_at = _now(self._clock)
            conn.execute(
                "UPDATE outbox SET status = 'sent', sent_at = ?, lease_until = NULL, "
                "last_error = NULL WHERE id IN ({})".format(",".join("?" * len(ids))),
                [sent_at, *ids],
            )
            conn.commit()
            return

        status_code = result.get("status_code")
        err = str(result.get("error") or "")
        if status_code == 429:
            retry = float(result.get("retry_after") or 1.0)
            next_at = _now(self._clock) + retry + 0.5
            conn.execute(
                "UPDATE outbox SET status = 'pending', next_attempt_at = ?, lease_until = NULL, "
                "last_error = ? WHERE id IN ({})".format(",".join("?" * len(ids))),
                [next_at, err[:300], *ids],
            )
            self._push_rate_back(conn, chat_id, retry)
            conn.commit()
            return

        if status_code == 400 and html_retry == 0 and parse_mode == "HTML":
            if "parse" in err.lower() or "entity" in err.lower():
                plain = strip_html(text)
                conn.execute(
                    "UPDATE outbox SET status = 'pending', next_attempt_at = ?, "
                    "parse_mode = NULL, text = ?, html_retry = 1, lease_until = NULL, "
                    "last_error = ? WHERE id = ?",
                    (_now(self._clock), plain, err[:300], ids[0]),
                )
                for rid in ids[1:]:
                    conn.execute(
                        "UPDATE outbox SET status = 'sent', sent_at = ?, "
                        "last_error = 'coalesced_html_retry' WHERE id = ?",
                        (_now(self._clock), rid),
                    )
                conn.commit()
                return

        if status_code == 400:
            conn.execute(
                "UPDATE outbox SET status = 'failed', last_error = ?, lease_until = NULL, "
                "sent_at = ? WHERE id IN ({})".format(",".join("?" * len(ids))),
                [err[:300], _now(self._clock), *ids],
            )
            conn.commit()
            return

        in_clause = ",".join("?" * len(ids))
        attempts = int(
            conn.execute(
                f"SELECT MAX(attempts) FROM outbox WHERE id IN ({in_clause})",
                ids,
            ).fetchone()[0]
            or 0
        )
        attempts += 1
        if attempts >= MAX_ATTEMPTS:
            conn.execute(
                "UPDATE outbox SET status = 'failed', attempts = ?, last_error = ?, "
                "lease_until = NULL, sent_at = ? WHERE id IN ({})".format(",".join("?" * len(ids))),
                [attempts, err[:300], _now(self._clock), *ids],
            )
        else:
            backoff = min(300.0, 2.0 ** attempts)
            next_at = _now(self._clock) + backoff
            pending_sql = (
                "UPDATE outbox SET status = 'pending', attempts = ?, next_attempt_at = ?, "
                f"lease_until = NULL, last_error = ? WHERE id IN ({in_clause})"
            )
            conn.execute(pending_sql, [attempts, next_at, err[:300], *ids])
        conn.commit()