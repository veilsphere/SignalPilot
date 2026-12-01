"""Regression tests from heavy bug hunt after 4e93fed."""

from __future__ import annotations

from pathlib import Path

import pytest

from signalpilot.config import load_config
from signalpilot.exchange.paper import PaperBroker
from signalpilot.execution.idempotency import infer_leg_from_client_order_id, make_client_order_id
from signalpilot.execution.manager import ExecutionManager
from signalpilot.execution.reconcile_unknown import reconcile_unknown_orders
from signalpilot.execution.states import OrderState
from signalpilot.notify.telegram import TelegramNotifier
from signalpilot.notify.telegram_bridge import execution_control_for
from signalpilot.storage import db as storage


def test_infer_leg_avoids_sl_substring_in_entry_id() -> None:
    cid = make_client_order_id("aslsignal", "entry", 0)
    assert infer_leg_from_client_order_id(cid) == "entry"
    assert infer_leg_from_client_order_id(make_client_order_id("s1", "sl", 1)) == "sl"


def test_reconcile_unknown_canceled_not_filled(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "b1.db")
    storage.init_schema(conn)
    storage.upsert_order(
        conn,
        client_order_id="c1",
        exchange_order_id=None,
        signal_id="s",
        leg="entry",
        symbol="BTC/USDT",
        side="buy",
        status="unknown",
        qty=1.0,
        filled=0.0,
        price=100.0,
    )

    class _Ad:
        def supports_client_order_id(self) -> bool:
            return True

        def fetch_order(self, oid: str, sym: str | None, *, client_order_id: str | None) -> dict:
            return {"id": "ex", "status": "canceled", "filled": 0.0}

    reconcile_unknown_orders(conn, _Ad())
    row = storage.get_order_by_client_id(conn, "c1")
    assert row is not None
    assert str(row["status"]).upper() == OrderState.cancelled.value
    cur = conn.execute(
        "SELECT to_state FROM state_transitions WHERE entity_id='c1' ORDER BY id DESC LIMIT 1"
    )
    assert cur.fetchone()["to_state"] == OrderState.cancelled.value
    conn.close()


def test_telegram_resume_blocked_when_killed(tmp_path: Path) -> None:
    cfg = load_config(overrides={"mode": "paper", "risk": {"daily_loss_limit_pct": 0.1}})
    conn = storage.connect(tmp_path / "b2.db")
    storage.init_schema(conn)
    mgr = ExecutionManager(cfg, PaperBroker(), conn)
    mgr.risk_guard.record_realized_pnl(-1000.0, equity=1000.0)
    assert mgr.risk_guard.state.killed
    ctl = execution_control_for(mgr)
    bot = TelegramNotifier(token=None, allowed_chat_ids=[1], execution_control=ctl)
    from signalpilot.gui.i18n import t

    intro = bot.handle_command("/resume", chat_id=1)
    assert intro.reply_markup
    tok = bot._pending_confirm[1]["token"]
    out = bot.handle_command(f"/confirm {tok}", chat_id=1)
    assert out.text == t("telegram_resume_blocked", "en")
    conn.close()


def test_crash_recovery_adopts_entry_leg(tmp_path: Path) -> None:
    from signalpilot.execution.crash_recovery import recover_crash_before_persist
    from signalpilot.execution.states import OrderState

    conn = storage.connect(tmp_path / "b3.db")
    storage.init_schema(conn)
    broker = PaperBroker()
    broker.connect()
    broker.seed_market("BTC/USDT")
    cid = make_client_order_id("xslsignal", "entry", 0)
    storage.append_state_transition(
        conn,
        entity_type="order",
        entity_id=cid,
        from_state=None,
        to_state=OrderState.submitting.value,
        detail="xslsignal",
    )
    broker.create_order("BTC/USDT", "buy", "limit", 0.01, 100.0, client_order_id=cid)
    adopted = recover_crash_before_persist(conn, broker)
    assert cid in adopted
    row = storage.get_order_by_client_id(conn, cid)
    assert row is not None
    assert str(row["leg"]).lower() == "entry"
    conn.close()