"""Manual close from the dashboard and Telegram (confirmed, allowlisted)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from signalpilot.config import load_config
from signalpilot.exchange.paper import PaperBroker
from signalpilot.execution.manager import ExecutionManager
from signalpilot.execution.operator_close import close_open_signal
from signalpilot.gui.app import create_app
from signalpilot.notify.telegram import (
    CALLBACK_CLOSE_ASK_PREFIX,
    CALLBACK_CONFIRM_PREFIX,
    TelegramNotifier,
)
from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel
from signalpilot.storage import db as storage
from tests.gui_login_helpers import csrf_from_html, ensure_gui_password_and_login


def _sig(sid: str = "sig-close") -> NormalizedSignal:
    return NormalizedSignal(
        id=sid,
        symbol="BTCUSDT",
        side="long",
        entry=100.0,
        sl=95.0,
        initial_sl=95.0,
        account_risk_pct=1.0,  # 0.2% is below default min_risk_pct=0.25
        tps=[TakeProfitLevel(price=105.0)],
        status="open",
        created_at=datetime.now(UTC),
        raw={"id": sid},
    )


def _seeded_manager(tmp_path: Path) -> ExecutionManager:
    cfg = load_config(
        overrides={
            "mode": "paper",
            "entry": {"type": "market", "max_slippage_pct": 1.0},
            "recovery": {"block_entries_until_reconciled": False},
        }
    )
    conn = storage.connect(tmp_path / "close.db")
    storage.init_schema(conn)
    broker = PaperBroker(starting_balance_usdt=10_000.0, max_slippage_pct=1.0)
    broker.connect()
    broker.seed_market("BTC/USDT", amount_step=0.0001, min_cost=1.0)
    broker.set_ticker("BTC/USDT", last=100.0, bid=99.95, ask=100.05)
    mgr = ExecutionManager(cfg, broker, conn)
    mgr.mark_reconciled()
    mgr.start()
    result = mgr.handle_signal_opened(_sig())
    assert result["ok"] is True
    return mgr


def test_operator_close_helper_flattens_and_cancels(tmp_path: Path) -> None:
    mgr = _seeded_manager(tmp_path)
    out = close_open_signal(
        cfg=mgr.config,
        conn=mgr.conn,
        signal_id="sig-close",
        actor="admin",
        source="test",
        manager=mgr,
    )
    assert out["ok"] is True
    assert "pnl" not in out
    pos = storage.get_position(mgr.conn, "sig-close")
    assert pos is None or str(pos.get("status")) == "closed" or float(pos.get("qty") or 0) == 0.0
    rows = mgr.conn.execute(
        "SELECT action FROM risk_audit WHERE action = 'operator_close'"
    ).fetchall()
    assert rows


@pytest.fixture
def gui_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIGNALPILOT_ENV_FILE", "")
    (tmp_path / "configs").mkdir()
    (tmp_path / "data").mkdir()
    db_path = (tmp_path / "data" / "signalpilot.db").resolve()
    (tmp_path / "configs" / "local.yaml").write_text(
        "mode: paper\n"
        f"data_dir: {tmp_path / 'data'}\n"
        f"db_path: {db_path}\n"
        "process_state: stopped\n",
        encoding="utf-8",
    )
    from signalpilot.gui.botctl import BotStatus

    monkeypatch.setattr(
        "signalpilot.gui.botctl.BotController.status",
        lambda self: BotStatus(running=False, pid=None),
        raising=False,
    )
    monkeypatch.setattr(
        "signalpilot.gui.routes.probe_cached",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "signalpilot.gui.routes.fetch_header_tickers",
        lambda *args, **kwargs: [],
    )
    app = create_app(
        host="127.0.0.1",
        root=tmp_path,
        config_path=tmp_path / "configs" / "local.yaml",
        env_path=tmp_path / ".env",
        data_dir=tmp_path / "data",
        default_lang="en",
    )
    with TestClient(app) as client:
        ensure_gui_password_and_login(client, tmp_path / "data")
        yield client


def test_gui_close_requires_csrf_and_closes_position(
    tmp_path: Path, gui_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from signalpilot.gui import routes as gui_routes
    from signalpilot.gui.botctl import BotStatus
    from signalpilot.gui.configio import load_app_config

    monkeypatch.setattr(
        "signalpilot.gui.botctl.BotController.status",
        lambda self: BotStatus(running=False, pid=None),
    )

    cfg = load_app_config(tmp_path / "configs" / "local.yaml")
    assert cfg.db_path is not None
    conn = storage.connect(cfg.db_path)
    storage.init_schema(conn)
    storage.upsert_position(
        conn,
        signal_id="gui-1",
        symbol="BTC/USDT",
        side="long",
        qty=0.01,
        entry_price=100.0,
        status="open",
        has_stop=True,
    )
    broker = PaperBroker(starting_balance_usdt=10_000.0, max_slippage_pct=1.0)
    broker.connect()
    broker.seed_market("BTC/USDT", amount_step=0.0001, min_cost=1.0)
    broker.set_ticker("BTC/USDT", last=100.0, bid=99.95, ask=100.05)
    broker.account.positions["BTC/USDT"] = {"size": 0.01, "entry_price": 100.0}

    def _adapter(_cfg, _secrets):  # type: ignore[no-untyped-def]
        return broker

    monkeypatch.setattr(gui_routes, "create_adapter", _adapter)
    monkeypatch.setattr("signalpilot.execution.operator_close.create_adapter", _adapter)

    page = gui_client.get("/system/positions")
    assert page.status_code == 200
    assert "gui-1" in page.text
    assert 'action="/system/positions/close"' in page.text
    assert "data-confirm=" in page.text
    token = csrf_from_html(page.text)

    denied = gui_client.post(
        "/system/positions/close",
        data={"csrf_token": "bogus", "signal_id": "gui-1"},
        follow_redirects=False,
    )
    assert denied.status_code == 303
    assert "csrf" in (denied.headers.get("location") or "")

    closed = gui_client.post(
        "/system/positions/close",
        data={"csrf_token": token, "signal_id": "gui-1"},
        follow_redirects=False,
    )
    assert closed.status_code == 303
    assert "flash=closed" in (closed.headers.get("location") or "")
    pos = storage.get_position(conn, "gui-1")
    assert pos is None or str(pos.get("status")) == "closed" or float(pos.get("qty") or 0) == 0.0
    audit = conn.execute(
        "SELECT action, detail FROM risk_audit WHERE action = 'operator_close'"
    ).fetchall()
    assert audit
    conn.close()


def test_telegram_close_callback_allowlist_and_confirm(tmp_path: Path) -> None:
    mgr = _seeded_manager(tmp_path)
    calls: list[str] = []

    class _Ctl:
        def close_signal(self, signal_id: str, *, actor: str, source: str) -> dict[str, object]:
            calls.append(signal_id)
            return close_open_signal(
                cfg=mgr.config,
                conn=mgr.conn,
                signal_id=signal_id,
                actor=actor,
                source=source,
                manager=mgr,
            )

    bot = TelegramNotifier(
        token=None,
        allowed_chat_ids=[7],
        execution_control=_Ctl(),
        context_provider=lambda: {
            "mode": "paper",
            "state": "running",
            "open_positions": 1,
            "positions": [{"signal_id": "sig-close", "symbol": "BTC/USDT", "side": "long", "qty": 0.01}],
            "killed": False,
        },
    )
    # Strangers get an empty response — no close starts.
    assert bot.handle_command("/close sig-close", chat_id=99).text == ""
    assert calls == []

    listed = bot.handle_command("/positions", chat_id=7)
    assert "sig-close" in listed.text
    assert listed.reply_markup is not None
    rows = listed.reply_markup["inline_keyboard"]
    ask = rows[0][0]["callback_data"]
    assert ask.startswith(CALLBACK_CLOSE_ASK_PREFIX)

    confirm = bot.handle_callback(ask, chat_id=7)
    assert "sig-close" in confirm.text
    assert confirm.reply_markup is not None
    confirm_data = confirm.reply_markup["inline_keyboard"][0][0]["callback_data"]
    assert confirm_data.startswith(CALLBACK_CONFIRM_PREFIX)
    assert calls == []  # not closed until confirm

    done = bot.handle_callback(confirm_data, chat_id=7)
    assert calls == ["sig-close"]
    assert "sig-close" in done.text
    pos = storage.get_position(mgr.conn, "sig-close")
    assert pos is None or str(pos.get("status")) == "closed" or float(pos.get("qty") or 0) == 0.0

    # Expired or invalid confirm does nothing new.
    stale = bot.handle_callback(confirm_data, chat_id=7)
    assert "invalid" in stale.text.lower() or "expired" in stale.text.lower() or stale.text != ""
    assert calls == ["sig-close"]
