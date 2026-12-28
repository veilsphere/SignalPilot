"""Bug hunt: transient entry skips, Telegram settings 500s, shadow leverage."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from fastapi.testclient import TestClient

from signalpilot.config import load_config
from signalpilot.exchange.paper import PaperBroker
from signalpilot.exchange.shadow import ShadowExchangeWrapper
from signalpilot.execution.entry_reasons import is_transient_entry_reason
from signalpilot.execution.manager import ExecutionManager
from signalpilot.gui.app import create_app
from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel
from signalpilot.signals.poller import SignalPoller
from signalpilot.storage import db as storage
from tests.gui_login_helpers import csrf_from_html, ensure_gui_password_and_login


def _signal(sid: str = "t114") -> NormalizedSignal:
    return NormalizedSignal(
        id=sid,
        strategy_id="1",
        symbol="BTCUSDT",
        side="long",
        entry=100.0,
        sl=95.0,
        initial_sl=95.0,
        account_risk_pct=1.0,
        tps=[TakeProfitLevel(price=105.0, id="tp1")],
        status="open",
        created_at=datetime.now(UTC),
        raw={"id": sid},
    )


def _mgr(tmp_path: Path, *, start: bool = False) -> tuple[ExecutionManager, object]:
    cfg = load_config(
        overrides={
            "mode": "paper",
            "entry": {"type": "market", "max_slippage_pct": 1.0},
        }
    )
    conn = storage.connect(tmp_path / "t114.db")
    storage.init_schema(conn)
    broker = PaperBroker(starting_balance_usdt=10_000.0, max_slippage_pct=1.0)
    broker.connect()
    broker.seed_market("BTC/USDT", amount_step=0.0001, min_cost=1.0)
    broker.set_ticker("BTC/USDT", last=100.0, bid=99.95, ask=100.05)
    mgr = ExecutionManager(cfg, broker, conn)
    mgr.mark_reconciled()
    if start:
        mgr.start()
    return mgr, conn


def test_transient_reasons_are_classified() -> None:
    assert is_transient_entry_reason("awaiting_reconcile")
    assert is_transient_entry_reason("process_stopped")
    assert is_transient_entry_reason("process_paused")
    assert is_transient_entry_reason("create_order:timeout")
    assert is_transient_entry_reason("leverage:denied")
    assert is_transient_entry_reason("emergency_block")
    assert is_transient_entry_reason("regime_block")
    assert is_transient_entry_reason("killed:daily_loss")
    assert not is_transient_entry_reason("max_portfolio_risk_pct")
    assert not is_transient_entry_reason("too_old")
    assert not is_transient_entry_reason("sizing_reject")


def test_stopped_entry_is_not_permanently_skipped(tmp_path: Path) -> None:
    mgr, conn = _mgr(tmp_path, start=False)
    storage.upsert_processed(
        conn, signal_id="t114", status="open", raw_hash="hash-t114", skip_reason=None
    )
    storage.enqueue_signal(
        conn,
        signal_id="t114",
        idempotency_key="t114:hash-t114",
        payload_json="{}",
    )
    result = mgr.handle_signal_opened(_signal())
    assert result["ok"] is False
    assert result["reason"] == "process_stopped"
    row = conn.execute("SELECT status FROM signal_queue WHERE signal_id = ?", ("t114",)).fetchone()
    assert row is not None and row["status"] == "pending"
    processed = storage.get_processed(conn, "t114")
    assert processed is not None
    assert processed.skip_reason == "process_stopped"
    assert storage.should_skip_unchanged(conn, "t114", "hash-t114") is None

    mgr.start()
    retry = mgr.handle_signal_opened(_signal())
    assert retry["ok"] is True, retry
    row = conn.execute("SELECT status FROM signal_queue WHERE signal_id = ?", ("t114",)).fetchone()
    assert row is not None and row["status"] == "done"
    processed = storage.get_processed(conn, "t114")
    assert processed is not None
    assert processed.skip_reason is None
    conn.close()


def test_already_open_is_success_not_a_skip(tmp_path: Path) -> None:
    mgr, conn = _mgr(tmp_path, start=True)
    first = mgr.handle_signal_opened(_signal("open1"))
    assert first["ok"] is True, first
    storage.upsert_processed(
        conn, signal_id="open1", status="open", raw_hash="hash-open1", skip_reason=None
    )
    second = mgr.handle_signal_opened(_signal("open1"))
    assert second["ok"] is True
    assert second.get("reason") == "already_open"
    processed = storage.get_processed(conn, "open1")
    assert processed is not None
    assert processed.skip_reason is None
    conn.close()


def test_poller_retries_transient_skip_but_not_permanent(tmp_path: Path) -> None:
    from signalpilot.config import AppConfig, SignalsFilterConfig
    from signalpilot.signals.client import MtbClient
    from signalpilot.signals.events import SignalEvent

    class _StubClient(MtbClient):
        def __init__(self) -> None:  # noqa: D107
            pass

        def get_signal(self, signal_id: str):  # type: ignore[no-untyped-def]
            raise AssertionError("refresh should be disabled")

    conn = storage.connect(tmp_path / "poll.db")
    storage.init_schema(conn)
    cfg = AppConfig(
        signals=SignalsFilterConfig(
            require_sl=True, require_at_least_one_tp=True, max_age_seconds=0
        )
    )
    events: list[SignalEvent] = []
    poller = SignalPoller(
        _StubClient(),  # type: ignore[arg-type]
        conn,
        cfg,
        on_event=events.append,
        refresh_truncated=False,
    )
    signal = _signal("retry1")
    first = poller.process_signal(signal)
    assert [e.kind for e in first] == ["SignalOpened"]

    existing = storage.get_processed(conn, "retry1")
    assert existing is not None and existing.raw_hash
    storage.upsert_processed(
        conn,
        signal_id="retry1",
        status=existing.last_status,
        raw_hash=existing.raw_hash,
        skip_reason="awaiting_reconcile",
    )
    events.clear()
    second = poller.process_signal(signal)
    assert [e.kind for e in second] == ["SignalOpened"]

    storage.upsert_processed(
        conn,
        signal_id="retry1",
        status=existing.last_status,
        raw_hash=existing.raw_hash,
        skip_reason="max_portfolio_risk_pct",
    )
    events.clear()
    third = poller.process_signal(signal)
    assert third == []
    conn.close()


def test_shadow_wrapper_does_not_forward_leverage() -> None:
    class _Inner:
        def __init__(self) -> None:
            self.calls: list[tuple[object, object]] = []

        def set_leverage_and_margin(self, *args: object, **kwargs: object) -> None:
            self.calls.append((args, kwargs))

        def withdraw(self, *args: object, **kwargs: object) -> None:
            raise AssertionError("withdraw must not be forwarded")

    inner = _Inner()
    shadow = ShadowExchangeWrapper(inner)
    shadow.set_leverage_and_margin("BTC/USDT", 25, "cross")
    assert inner.calls == []
    assert shadow.planned_orders[-1]["fn"] == "set_leverage_and_margin"
    import pytest

    from signalpilot.exchange.adapter import CapabilityError

    with pytest.raises(CapabilityError):
        shadow.withdraw("USDT", 10)  # type: ignore[attr-defined]


def test_telegram_invalid_digest_or_poll_is_not_500(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIGNALPILOT_ENV_FILE", str(tmp_path / ".env"))
    (tmp_path / "configs").mkdir()
    (tmp_path / "data").mkdir()
    (tmp_path / ".env").write_text("", encoding="utf-8")
    (tmp_path / "configs" / "local.yaml").write_text("mode: paper\n", encoding="utf-8")
    app = create_app(
        host="127.0.0.1",
        root=tmp_path,
        config_path=tmp_path / "configs" / "local.yaml",
        env_path=tmp_path / ".env",
        data_dir=tmp_path / "data",
    )
    client = TestClient(app)
    ensure_gui_password_and_login(client, tmp_path / "data")
    page = client.get("/system/telegram")
    token = csrf_from_html(page.text)
    bad = client.post(
        "/system/telegram/save",
        data={
            "csrf_token": token,
            "chat_id": "42",
            "enabled": "on",
            "telegram_on": "on",
            "digest_hour": "24",
            "poll_seconds": "2",
        },
        follow_redirects=False,
    )
    assert bad.status_code == 303
    assert "telegram_settings" in bad.headers["location"]
    follow = client.get("/system/telegram")
    assert follow.status_code == 200
    assert (
        "0–23" in follow.text
        or "0-23" in follow.text
        or "telegram_error_settings" not in follow.text
    )
    # The error flash should be visible as translated copy, not a 500.
    assert "Internal Server Error" not in follow.text

    token = csrf_from_html(client.get("/system/telegram").text)
    bad_poll = client.post(
        "/system/telegram/save",
        data={
            "csrf_token": token,
            "chat_id": "42",
            "enabled": "on",
            "telegram_on": "on",
            "digest_hour": "8",
            "poll_seconds": "0.1",
        },
        follow_redirects=False,
    )
    assert bad_poll.status_code == 303
    assert "telegram_settings" in bad_poll.headers["location"]
    # Valid values still save.
    token = csrf_from_html(client.get("/system/telegram").text)
    ok = client.post(
        "/system/telegram/save",
        data={
            "csrf_token": token,
            "chat_id": "42",
            "enabled": "on",
            "telegram_on": "on",
            "digest_hour": "8",
            "poll_seconds": "2",
        },
        follow_redirects=False,
    )
    assert ok.status_code == 303
    assert "telegram_saved" in ok.headers["location"]
