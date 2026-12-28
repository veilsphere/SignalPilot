"""Stop-all must halt new entries; closed local trades must not look new in the panel."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from signalpilot.config import load_config
from signalpilot.execution.entry_halt import halt_new_entries, resume_new_entries
from signalpilot.execution.fill_monitor import FillMonitor
from signalpilot.execution.manager import ExecutionManager
from signalpilot.execution.operator_close import stop_all_open_trades
from signalpilot.gui.account_feed import classify_outcome
from signalpilot.risk.limits import KillReason, RiskGuard
from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel
from signalpilot.signals.poller import SignalPoller
from signalpilot.storage import db as storage


class FakeAdapter:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.orders: dict = {}
        self.position = None
        self.fail_create = False

    def supports_client_order_id(self) -> bool:
        return True

    def load_markets(self) -> dict:
        return {}

    def fetch_balance_quote(self, _quote: str) -> float:
        self.calls.append("balance")
        return 10_000.0

    def fetch_ticker(self, symbol: str) -> dict:
        self.calls.append("ticker")
        return {"symbol": symbol, "last": 100.0}

    def fetch_order(self, oid, symbol=None, *, client_order_id=None):
        self.calls.append("fetch_order")
        return self.orders.get(client_order_id or "")

    def fetch_position(self, symbol):
        self.calls.append("fetch_position")
        return self.position

    def create_order(self, *a, **k):
        self.calls.append("create_order")
        if self.fail_create:
            raise RuntimeError("venue down")
        return {"id": "x", "status": "closed", "filled": k.get("amount") or 1}

    def cancel_order(self, *a, **k):
        self.calls.append("cancel_order")
        return {}

    def place_protective_stop(self, *a, **k):
        self.calls.append("stop")
        return {"id": "sl", "status": "open"}

    def place_take_profit(self, *a, **k):
        self.calls.append("tp")
        return {"id": "tp", "status": "open"}


def _sig(sid: str = "s1", **kw) -> NormalizedSignal:
    base = {
        "id": sid,
        "symbol": "BTCUSDT",
        "side": "long",
        "entry": 100.0,
        "sl": 95.0,
        "initial_sl": 95.0,
        "tps": [TakeProfitLevel(price=105.0)],
        "status": "open",
        "created_at": datetime.now(UTC),
        "raw": {"id": sid, "status": "open"},
    }
    base.update(kw)
    return NormalizedSignal(**base)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    cfg = load_config(
        overrides={
            "mode": "paper",
            "data_dir": str(tmp_path / "data"),
            "exchange": {"market_type": "usdt_swap"},
            "exits": {"honor_site_close": True},
            "recovery": {"block_entries_until_reconciled": False},
            "signals": {"follow_api": True},
        }
    )
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    ad = FakeAdapter()
    mgr = ExecutionManager(cfg, ad, conn)
    mgr.start()
    return mgr, ad, cfg


def _open_pos(mgr: ExecutionManager, sid: str = "s1", qty: float = 1.0) -> None:
    storage.upsert_position(
        mgr.conn,
        signal_id=sid,
        symbol="BTC/USDT",
        side="long",
        qty=qty,
        entry_price=100.0,
        status="open",
        has_stop=True,
    )
    storage.upsert_order(
        mgr.conn,
        client_order_id=f"{sid}-sl",
        exchange_order_id="e",
        signal_id=sid,
        leg="sl",
        symbol="BTC/USDT",
        side="sell",
        status="open",
        qty=qty,
        filled=0.0,
        price=95.0,
    )


def test_stop_all_halts_entries_until_resume_even_with_follow_api(env) -> None:
    mgr, ad, cfg = env
    _open_pos(mgr)
    result = stop_all_open_trades(cfg=cfg, conn=mgr.conn, actor="ali", source="cli", manager=mgr)
    assert result["ok"] and result["halted"] and "s1" in result["closed"]
    ad.calls.clear()
    # A later poll must not place a new entry (and must not even hit the ticker).
    opened = mgr.handle_signal_opened(_sig("new1"))
    assert opened["ok"] is False and opened["reason"] == "emergency_block"
    assert "ticker" not in ad.calls and "create_order" not in ad.calls
    # Halt survives a new manager (restart).
    mgr2 = ExecutionManager(cfg, ad, mgr.conn)
    mgr2.start()
    again = mgr2.handle_signal_opened(_sig("new2"))
    assert again["ok"] is False and again["reason"] == "emergency_block"
    # Explicit resume allows entries again.
    assert resume_new_entries(mgr.conn, actor="ali", source="cli")["ok"] is True
    mgr2._reload_entry_gates()
    # After resume, entry path is no longer emergency-blocked (may still size/place).
    resumed = mgr2._execute_signal_opened(_sig("new3"))
    assert resumed.get("reason") != "emergency_block"


def test_halt_is_visible_to_already_running_manager(env) -> None:
    mgr, ad, cfg = env
    halt_new_entries(mgr.conn, actor="ali", source="dashboard")
    # Manager was started before the halt: it must re-read sqlite.
    res = mgr.handle_signal_opened(_sig("late"))
    assert res["ok"] is False and res["reason"] == "emergency_block"


def test_halt_does_not_block_protection_or_closes(env) -> None:
    mgr, ad, cfg = env
    _open_pos(mgr)
    halt_new_entries(mgr.conn, actor="ali", source="cli")
    # Close still works.
    assert mgr.handle_site_close(_sig(), force=True)["ok"] is True
    _open_pos(mgr, "s2")
    # Fill monitor still protects / records a TP.
    storage.upsert_order(
        mgr.conn,
        client_order_id="s2-tp1",
        exchange_order_id="t",
        signal_id="s2",
        leg="tp1",
        symbol="BTC/USDT",
        side="sell",
        status="open",
        qty=0.5,
        filled=0.0,
        price=105.0,
    )
    ad.orders["s2-tp1"] = {"status": "closed", "filled": 0.5}
    ad.position = {"contracts": 0.5}
    rep = FillMonitor(mgr, interval_s=30, max_lookups=10).run_once()
    assert ("tp_fill", "s2") in rep["events"]
    # Late-fill protection still places a stop.
    storage.enqueue_signal(
        mgr.conn, signal_id="s3", idempotency_key="k", payload_json=_sig("s3").model_dump_json()
    )
    storage.upsert_order(
        mgr.conn,
        client_order_id="s3-entry",
        exchange_order_id="e3",
        signal_id="s3",
        leg="entry",
        symbol="BTC/USDT",
        side="buy",
        status="open",
        qty=1.0,
        filled=0.0,
        price=100.0,
    )
    ad.orders["s3-entry"] = {"status": "closed", "filled": 1.0, "average": 100.0}
    FillMonitor(mgr, interval_s=30).run_once()
    assert "stop" in ad.calls


def test_kill_switch_blocks_new_entries(env) -> None:
    mgr, ad, cfg = env
    RiskGuard(mgr.conn, cfg.risk).kill(KillReason.manual)
    res = mgr.handle_signal_opened(_sig("k1"))
    assert res["ok"] is False and str(res["reason"]).startswith("killed")


def test_stop_all_then_resume_does_not_clear_kill(env) -> None:
    mgr, ad, cfg = env
    RiskGuard(mgr.conn, cfg.risk).kill(KillReason.manual)
    halt_new_entries(mgr.conn, actor="ali", source="cli")
    result = resume_new_entries(mgr.conn, actor="ali", source="cli")
    assert result["ok"] is False and result["reason"] == "killed"
    assert mgr.handle_signal_opened(_sig("k2"))["ok"] is False


def test_classify_closed_position_not_entered_despite_open_api_status() -> None:
    row = {
        "last_status": "open",
        "pos_status": "closed",
        "queue_status": "done",
        "order_status": "closed",
        "skip_reason": None,
    }
    outcome, _ = classify_outcome(row)
    assert outcome == "closed"


def test_poll_does_not_reopen_or_bump_locally_closed_signal(env, tmp_path: Path) -> None:
    mgr, ad, cfg = env
    storage.upsert_position(
        mgr.conn,
        signal_id="old",
        symbol="BTC/USDT",
        side="long",
        qty=0.0,
        entry_price=100.0,
        status="closed",
        has_stop=False,
    )
    # Site still open; we closed locally (TP). site_status stays open.
    storage.upsert_processed(
        mgr.conn,
        signal_id="old",
        status="open",
        raw_hash="abc",
        symbol="BTC/USDT",
        side="long",
        now_iso="2026-12-01T12:00:00+00:00",
    )
    storage.mark_signal_locally_closed(mgr.conn, "old", now_iso="2026-12-01T12:00:00+00:00")
    before = storage.get_processed(mgr.conn, "old")
    assert before is not None and before.last_seen_at.startswith("2026-12-01")
    assert before.site_status == "open" and before.locally_closed is True
    poller = SignalPoller(client=None, conn=mgr.conn, config=cfg)  # type: ignore[arg-type]
    sig = _sig("old")
    events = poller.process_signal(sig)
    assert events == []
    after = storage.get_processed(mgr.conn, "old")
    assert after is not None
    assert after.last_status == "closed"
    assert after.site_status == "open"
    assert after.last_seen_at == before.last_seen_at


def test_unchanged_open_poll_does_not_bump_last_seen(env) -> None:
    mgr, _, cfg = env
    sig = _sig("p1")
    raw = sig.raw_hash()
    storage.upsert_processed(
        mgr.conn,
        signal_id="p1",
        status="open",
        raw_hash=raw,
        symbol="BTC/USDT",
        side="long",
        now_iso="2026-12-01T08:00:00+00:00",
    )
    storage.upsert_processed(
        mgr.conn,
        signal_id="p1",
        status="open",
        raw_hash=raw,
        symbol="BTC/USDT",
        side="long",
    )
    row = storage.get_processed(mgr.conn, "p1")
    assert row is not None
    assert row.last_seen_at.startswith("2026-12-01T08:00:00")
