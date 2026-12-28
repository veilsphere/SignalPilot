"""MTB execution-event delivery: lifecycle-only, live-only, retry, backfill."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from signalpilot.cli import app
from signalpilot.feedback.mtb import (
    backfill_execution_events,
    deliver_lifecycle_events,
    flush_outbox,
    load_execution_events_api_key,
    record_event,
    stable_event_id,
)
from signalpilot.storage import db as storage

BASE = "https://mytraderbot.online/api/v1"
KEY = "exec-events-test-key"
READ_KEY = "read-only-mtb-key"


def _conn(tmp_path: Path):
    conn = storage.connect(tmp_path / "events.db")
    storage.init_schema(conn)
    return conn


def _outbox_rows(conn) -> list[dict]:
    cur = conn.execute("SELECT * FROM mtb_feedback_outbox ORDER BY id ASC")
    return [dict(r) for r in cur.fetchall()]


def _fill_payload(sid: str = "sig-fill-1") -> dict:
    return {
        "signal_id": sid,
        "event_type": "ORDER_FILLED",
        "filled": 1.25,
        "filled_at": "2026-12-01T10:00:00+00:00",
        "fill_price": 101.5,
        "event_id": stable_event_id("ORDER_FILLED", sid),
    }


def _expiry_payload(sid: str = "df41ff92") -> dict:
    return {
        "signal_id": sid,
        "event_type": "ENTRY_EXPIRED",
        "filled": 0.0,
        "filled_at": None,
        "close_reason": "entry_expired",
        "unfilled": True,
        "expired_at": "2026-12-01T11:00:00+00:00",
        "reason": "entry_expired",
        "event_id": stable_event_id("ENTRY_EXPIRED", sid),
    }


class CaptureTransport(httpx.BaseTransport):
    def __init__(self, handler):
        self.handler = handler
        self.requests: list[httpx.Request] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.handler(request)


def _ok_handler(applied: bool = True):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "applied": applied})

    return handler


def test_dedicated_key_never_falls_back(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("SIGNALPILOT_MTB_EXECUTION_EVENTS_API_KEY", raising=False)
    monkeypatch.delenv("SIGNALPILOT_MTB_EXECUTION_EVENTS_API_KEY_FILE", raising=False)
    monkeypatch.setenv("SIGNALPILOT_MTB_API_KEY", READ_KEY)
    assert load_execution_events_api_key() is None
    key_file = tmp_path / "events.key"
    key_file.write_text(KEY + "\n", encoding="utf-8")
    monkeypatch.setenv("SIGNALPILOT_MTB_EXECUTION_EVENTS_API_KEY_FILE", str(key_file))
    assert load_execution_events_api_key() == KEY


def test_only_lifecycle_events_sent_legacy_untouched(tmp_path: Path) -> None:
    conn = _conn(tmp_path)
    for i in range(120):
        record_event(conn, "ORDER_SUBMITTED", {"signal_id": f"legacy-{i}"})
        record_event(conn, "PROTECTION_CONFIRMED", {"signal_id": f"legacy-{i}"})
        record_event(conn, "RISK_REJECTED", {"signal_id": f"legacy-{i}", "reason": "x"})
    record_event(conn, "ORDER_FILLED", _fill_payload("live-fill"), execution_mode="live")
    record_event(conn, "ENTRY_EXPIRED", _expiry_payload("live-exp"), execution_mode="live")
    transport = CaptureTransport(_ok_handler())
    sent = flush_outbox(conn, base_url=BASE, api_key=KEY, transport=transport)
    assert sent == 2
    bodies = [json.loads(r.content.decode("utf-8")) for r in transport.requests]
    assert {b["event_type"] for b in bodies} == {"ORDER_FILLED", "ENTRY_EXPIRED"}
    rows = _outbox_rows(conn)
    legacy = [r for r in rows if r["event_type"] not in {"ORDER_FILLED", "ENTRY_EXPIRED"}]
    assert legacy
    assert all(r["status"] == "pending" for r in legacy)
    lifecycle = [r for r in rows if r["event_type"] in {"ORDER_FILLED", "ENTRY_EXPIRED"}]
    assert all(r["status"] == "sent" for r in lifecycle)


def test_exact_payload_and_auth_header(tmp_path: Path) -> None:
    conn = _conn(tmp_path)
    fill = _fill_payload("abcd1234")
    expiry = _expiry_payload("df41ff92")
    record_event(conn, "ORDER_FILLED", fill, execution_mode="live")
    record_event(conn, "ENTRY_EXPIRED", expiry, execution_mode="live")
    transport = CaptureTransport(_ok_handler(applied=False))
    sent = deliver_lifecycle_events(conn, base_url=BASE, api_key=KEY, transport=transport)
    assert sent == 2
    assert transport.requests[0].headers["Authorization"] == f"Bearer {KEY}"
    fill_body = json.loads(transport.requests[0].content.decode("utf-8"))
    exp_body = json.loads(transport.requests[1].content.decode("utf-8"))
    assert fill_body == fill
    assert exp_body == expiry
    assert fill_body["signal_id"] == "abcd1234"
    assert exp_body["signal_id"] == "df41ff92"


def test_idempotent_200_and_terminal_409(tmp_path: Path) -> None:
    conn = _conn(tmp_path)
    record_event(conn, "ORDER_FILLED", _fill_payload("s200"), execution_mode="live")
    record_event(conn, "ENTRY_EXPIRED", _expiry_payload("s409"), execution_mode="live")

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if body["signal_id"] == "s409":
            return httpx.Response(409, json={"ok": False, "reason": "terminal_conflict"})
        return httpx.Response(200, json={"ok": True, "applied": False})

    transport = CaptureTransport(handler)
    sent = deliver_lifecycle_events(conn, base_url=BASE, api_key=KEY, transport=transport)
    assert sent == 1
    rows = {r["event_id"]: r for r in _outbox_rows(conn)}
    assert rows[stable_event_id("ORDER_FILLED", "s200")]["status"] == "sent"
    assert rows[stable_event_id("ENTRY_EXPIRED", "s409")]["status"] == "terminal"
    transport.requests.clear()
    again = deliver_lifecycle_events(conn, base_url=BASE, api_key=KEY, transport=transport)
    assert again == 0
    assert transport.requests == []


def test_retry_backoff_on_5xx_and_network(tmp_path: Path) -> None:
    conn = _conn(tmp_path)
    record_event(conn, "ORDER_FILLED", _fill_payload("retry-5xx"), execution_mode="live")
    calls = {"n": 0}

    def handler_5xx(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(503, json={"ok": False})

    transport = CaptureTransport(handler_5xx)
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    assert (
        deliver_lifecycle_events(conn, base_url=BASE, api_key=KEY, transport=transport, now=now)
        == 0
    )
    row = _outbox_rows(conn)[0]
    assert row["status"] == "pending"
    assert int(row["attempts"]) == 1
    assert row["next_attempt_at"]
    assert (
        deliver_lifecycle_events(conn, base_url=BASE, api_key=KEY, transport=transport, now=now)
        == 0
    )
    assert calls["n"] == 1
    later = now + timedelta(seconds=2)
    transport.handler = _ok_handler()
    assert (
        deliver_lifecycle_events(conn, base_url=BASE, api_key=KEY, transport=transport, now=later)
        == 1
    )

    conn2 = storage.connect(tmp_path / "net.db")
    storage.init_schema(conn2)
    record_event(conn2, "ENTRY_EXPIRED", _expiry_payload("retry-net"), execution_mode="live")

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    net = CaptureTransport(boom)
    assert deliver_lifecycle_events(conn2, base_url=BASE, api_key=KEY, transport=net, now=now) == 0
    nrow = _outbox_rows(conn2)[0]
    assert nrow["status"] == "pending"
    assert int(nrow["attempts"]) == 1


def test_auth_errors_keep_events(tmp_path: Path) -> None:
    conn = _conn(tmp_path)
    record_event(conn, "ORDER_FILLED", _fill_payload("auth1"), execution_mode="live")
    transport = CaptureTransport(lambda r: httpx.Response(401, json={"ok": False}))
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    assert (
        deliver_lifecycle_events(conn, base_url=BASE, api_key=KEY, transport=transport, now=now)
        == 0
    )
    row = _outbox_rows(conn)[0]
    assert row["status"] == "pending"
    assert int(row["attempts"]) == 1


def test_paper_and_shadow_not_sent(tmp_path: Path) -> None:
    conn = _conn(tmp_path)
    record_event(conn, "ORDER_FILLED", _fill_payload("paper-fill"), execution_mode="paper")
    record_event(conn, "ENTRY_EXPIRED", _expiry_payload("shadow-exp"), execution_mode="shadow")
    record_event(conn, "ORDER_FILLED", _fill_payload("testnet-fill"), execution_mode="testnet")
    record_event(conn, "ORDER_FILLED", _fill_payload("unknown-mode"))
    record_event(conn, "ORDER_FILLED", _fill_payload("live-paper-sig"), execution_mode="live")
    now = datetime.now(UTC).isoformat()
    conn.execute(
        """
        INSERT INTO signal_queue (
            signal_id, idempotency_key, payload_json, status, received_at, updated_at
        ) VALUES (?, ?, ?, 'done', ?, ?)
        """,
        (
            "live-paper-sig",
            "live-paper-sig",
            json.dumps({"id": "live-paper-sig", "channel": "paper", "raw": {"channel": "paper"}}),
            now,
            now,
        ),
    )
    conn.commit()
    transport = CaptureTransport(_ok_handler())
    sent = deliver_lifecycle_events(conn, base_url=BASE, api_key=KEY, transport=transport)
    assert sent == 0
    assert transport.requests == []
    pending_modes = {
        r["event_id"]: r["status"]
        for r in _outbox_rows(conn)
        if r["event_type"] == "ORDER_FILLED" or r["event_type"] == "ENTRY_EXPIRED"
    }
    assert pending_modes[stable_event_id("ORDER_FILLED", "paper-fill")] == "pending"
    assert pending_modes[stable_event_id("ORDER_FILLED", "unknown-mode")] == "pending"


def test_redirects_not_followed(tmp_path: Path) -> None:
    conn = _conn(tmp_path)
    record_event(conn, "ORDER_FILLED", _fill_payload("redir"), execution_mode="live")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://evil.example/steal"})

    transport = CaptureTransport(handler)
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    assert (
        deliver_lifecycle_events(conn, base_url=BASE, api_key=KEY, transport=transport, now=now)
        == 0
    )
    assert len(transport.requests) == 1
    assert _outbox_rows(conn)[0]["status"] == "pending"


def _seed_live_open(conn, sid: str, *, filled_at: str | None = None) -> None:
    storage.upsert_processed(
        conn, signal_id=sid, status="open", raw_hash="h", symbol="BTC/USDT", side="long"
    )
    if filled_at:
        storage.mark_signal_filled(conn, sid, filled_at=filled_at)
    storage.upsert_order(
        conn,
        client_order_id=f"{sid}-entry",
        exchange_order_id="ex1",
        signal_id=sid,
        leg="entry",
        symbol="BTC/USDT",
        side="buy",
        status="closed",
        qty=0.5,
        filled=0.5,
        price=25000.0,
    )
    storage.upsert_position(
        conn,
        signal_id=sid,
        symbol="BTC/USDT",
        side="long",
        qty=0.5,
        entry_price=25000.0,
        status="open",
        has_stop=True,
    )
    storage.insert_decision_snapshot(conn, signal_id=sid, mode="live", outcome="accepted")


def _seed_expired(conn, sid: str, *, mode: str = "live") -> None:
    storage.upsert_processed(
        conn, signal_id=sid, status="open", raw_hash="h", symbol="ETH/USDT", side="long"
    )
    storage.upsert_order(
        conn,
        client_order_id=f"{sid}-entry",
        exchange_order_id="ex2",
        signal_id=sid,
        leg="entry",
        symbol="ETH/USDT",
        side="buy",
        status="cancelled",
        qty=1.0,
        filled=0.0,
        price=1600.0,
    )
    storage.mark_entry_expired_unfilled(conn, sid)
    storage.insert_decision_snapshot(conn, signal_id=sid, mode=mode, outcome="accepted")


def test_backfill_open_fill_and_named_expiry(tmp_path: Path) -> None:
    conn = _conn(tmp_path)
    _seed_live_open(conn, "open-live")
    _seed_expired(conn, "exp-live")
    _seed_expired(conn, "exp-other")
    record_event(conn, "ORDER_SUBMITTED", {"signal_id": "legacy-keep"})
    record_event(conn, "ENTRY_EXPIRED", _expiry_payload("exp-other"), execution_mode="live")

    transport = CaptureTransport(_ok_handler())
    dry = backfill_execution_events(
        conn,
        expired_ids=["exp-live"],
        open_positions=True,
        dry_run=True,
        base_url=BASE,
        api_key=KEY,
        transport=transport,
    )
    assert transport.requests == []
    assert {r["event_type"] for r in dry} == {"ENTRY_EXPIRED", "ORDER_FILLED"}
    fill = next(r for r in dry if r["event_type"] == "ORDER_FILLED")
    assert fill["payload"]["filled"] == 0.5
    assert fill["payload"]["fill_price"] == 25000.0
    assert fill["payload"]["filled_at"]
    assert fill["payload"]["signal_id"] == "open-live"

    results = backfill_execution_events(
        conn,
        expired_ids=["exp-live"],
        open_positions=True,
        dry_run=False,
        base_url=BASE,
        api_key=KEY,
        transport=transport,
    )
    bodies = [json.loads(r.content.decode("utf-8")) for r in transport.requests]
    assert len(bodies) == 2
    assert {b["signal_id"] for b in bodies} == {"open-live", "exp-live"}
    expiry = next(b for b in bodies if b["event_type"] == "ENTRY_EXPIRED")
    assert expiry == {
        "signal_id": "exp-live",
        "event_type": "ENTRY_EXPIRED",
        "filled": 0.0,
        "filled_at": None,
        "close_reason": "entry_expired",
        "unfilled": True,
        "expired_at": expiry["expired_at"],
        "reason": "entry_expired",
        "event_id": "ENTRY_EXPIRED:exp-live",
    }
    fill_body = next(b for b in bodies if b["event_type"] == "ORDER_FILLED")
    assert set(fill_body) == {
        "signal_id",
        "event_type",
        "filled",
        "filled_at",
        "fill_price",
        "event_id",
    }
    assert fill_body["event_id"] == "ORDER_FILLED:open-live"
    rows = _outbox_rows(conn)
    legacy = [r for r in rows if r["event_type"] == "ORDER_SUBMITTED"]
    assert legacy and all(r["status"] == "pending" for r in legacy)
    other = storage.get_feedback_by_event_id(conn, "ENTRY_EXPIRED:exp-other")
    assert other is not None and other["status"] == "pending"
    assert all(r["ok"] for r in results)


def test_backfill_cli_dry_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIGNALPILOT_ENV_FILE", "")
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    cfg = tmp_path / "cfg.yaml"
    cfg.write_text(
        f"mode: live\ndata_dir: {data_dir}\ndb_path: {data_dir / 'signalpilot.db'}\n",
        encoding="utf-8",
    )
    conn = storage.connect(data_dir / "signalpilot.db")
    storage.init_schema(conn)
    _seed_expired(conn, "cli-exp")
    conn.close()
    result = CliRunner().invoke(
        app,
        ["backfill-execution-events", "--config", str(cfg), "--expired", "cli-exp", "--dry-run"],
    )
    assert result.exit_code == 0, result.output
    assert "ENTRY_EXPIRED cli-exp" in result.output
    assert "dry_run=True" in result.output
    assert KEY not in result.output


def test_backfill_historical_expiry_from_audit_log(tmp_path: Path) -> None:
    conn = _conn(tmp_path)
    sid = "aa02790f-full"
    _seed_expired(conn, sid)
    conn.execute(
        "UPDATE processed_signals SET last_status='closed', local_close_reason=NULL, "
        "filled_at=NULL WHERE id=?",
        (sid,),
    )
    conn.execute(
        "INSERT INTO risk_audit (action, detail, created_at) VALUES ('entry_expired', ?, ?)",
        ("signal=" + sid + " age_s=1814", "2026-12-26T18:36:45.435699+00:00"),
    )
    conn.commit()
    transport = CaptureTransport(_ok_handler())
    result = backfill_execution_events(
        conn,
        expired_ids=[sid],
        open_positions=False,
        dry_run=False,
        base_url=BASE,
        api_key=KEY,
        transport=transport,
    )
    assert result[0]["ok"]
    body = json.loads(transport.requests[0].content)
    assert body["expired_at"] == "2026-12-26T18:36:45.435699+00:00"

    # A prefix match must not authorize a different signal.
    _seed_expired(conn, "aa02790f")
    conn.execute(
        "UPDATE processed_signals SET last_status='closed', local_close_reason=NULL "
        "WHERE id='aa02790f'"
    )
    conn.commit()
    transport.requests.clear()
    result = backfill_execution_events(
        conn,
        expired_ids=["aa02790f"],
        open_positions=False,
        dry_run=False,
        base_url=BASE,
        api_key=KEY,
        transport=transport,
    )
    assert result[0]["reason"] == "not_marked_expired"
    assert not transport.requests
