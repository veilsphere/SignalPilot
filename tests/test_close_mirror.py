"""Site-close mirroring (MyTraderBot close -> exchange close). Fakes only: no network."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from signalpilot.config import load_config
from signalpilot.execution.close_mirror import SiteCloseMirror, get_row, is_site_closed
from signalpilot.execution.entry_halt import halt_new_entries
from signalpilot.execution.manager import ExecutionManager
from signalpilot.signals.client import MtbClient
from signalpilot.signals.models import NormalizedSignal, SignalListPage, TakeProfitLevel
from signalpilot.signals.poller import SignalPoller
from signalpilot.storage import db as storage


class FakeAdapter:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.position: dict[str, Any] | None = {"contracts": 100.0, "side": "long"}
        self.fail_create = False
        self.fail_position = False

    def supports_client_order_id(self) -> bool:
        return True

    def load_markets(self) -> dict:
        return {}

    def fetch_order(self, oid, symbol=None, *, client_order_id=None):  # type: ignore[no-untyped-def]
        self.calls.append(("fetch_order", {"cid": client_order_id}))
        return None

    def fetch_open_orders(self, symbol=None):  # type: ignore[no-untyped-def]
        self.calls.append(("fetch_open_orders", {"symbol": symbol}))
        return []

    def fetch_position(self, symbol):  # type: ignore[no-untyped-def]
        self.calls.append(("fetch_position", {"symbol": symbol}))
        if self.fail_position:
            raise RuntimeError("429 too many requests")
        return self.position

    def create_order(self, symbol, side, order_type, amount, price=None, **kw):  # type: ignore[no-untyped-def]
        call = {"side": side, "amount": amount, "type": order_type, **kw}
        self.calls.append(("create_order", call))
        if self.fail_create:
            raise RuntimeError("venue down")
        return {"id": "x", "status": "closed", "filled": amount}

    def cancel_order(self, oid, symbol=None, **kw):  # type: ignore[no-untyped-def]
        self.calls.append(("cancel_order", {"cid": kw.get("client_order_id"), "oid": oid}))
        return {}

    def names(self) -> list[str]:
        return [c[0] for c in self.calls]

    def creates(self) -> list[dict[str, Any]]:
        return [c[1] for c in self.calls if c[0] == "create_order"]


class FakeMtb:
    def __init__(self) -> None:
        self.status: dict[str, str] = {}
        self.fail = False
        self.calls = 0
        self.pages: list[SignalListPage] = []

    def get_signal(self, sid: str) -> NormalizedSignal:
        self.calls += 1
        if self.fail:
            raise RuntimeError("MTB outage")
        return NormalizedSignal(id=sid, status=self.status.get(sid, "open"), raw={"id": sid})

    def iter_signal_pages(self, **kw: Any) -> list[SignalListPage]:
        return self.pages


class Clock:
    def __init__(self) -> None:
        self.t = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += timedelta(seconds=seconds)


def _sig(sid: str = "s1", **kw: Any) -> NormalizedSignal:
    base: dict[str, Any] = {
        "id": sid,
        "symbol": "BTCUSDT",
        "side": "long",
        "entry": 100.0,
        "sl": 95.0,
        "tps": [TakeProfitLevel(price=105.0)],
        "status": "open",
        "created_at": datetime.now(UTC),
        "raw": {"id": sid},
    }
    base.update(kw)
    return NormalizedSignal(**base)


def _closed(sid: str = "s1", status: str = "closed", reason: str = "tp") -> NormalizedSignal:
    return _sig(sid, status=status, close_reason=reason, closed_at=datetime.now(UTC))


def _cfg(tmp_path: Path, **exits: Any):  # type: ignore[no-untyped-def]
    return load_config(
        overrides={
            "mode": "paper",
            "data_dir": str(tmp_path / "data"),
            "exchange": {"market_type": "usdt_swap"},
            "exits": {"honor_site_close": True, **exits},
            "recovery": {"block_entries_until_reconciled": False},
        }
    )


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    monkeypatch.chdir(tmp_path)
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    ad = FakeAdapter()
    mgr = ExecutionManager(_cfg(tmp_path), ad, conn)
    mgr.start()
    clock = Clock()
    mtb = FakeMtb()
    sent: list[str] = []
    mirror = SiteCloseMirror(mgr, client=mtb, notify=sent.append, clock=clock)
    return mgr, ad, mirror, clock, mtb, sent


def _open(mgr: ExecutionManager, sid: str = "s1", qty: float = 1.0) -> None:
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
    for cid, leg, price in ((f"{sid}-sl", "sl", 95.0), (f"{sid}-tp1", "tp1", 105.0)):
        storage.upsert_order(
            mgr.conn,
            client_order_id=cid,
            exchange_order_id="e-" + cid,
            signal_id=sid,
            leg=leg,
            symbol="BTC/USDT",
            side="sell",
            status="open",
            qty=qty,
            filled=0.0,
            price=price,
        )


def _legs(mgr: ExecutionManager, sid: str) -> set[str]:
    return {o["leg"] for o in storage.list_open_orders(mgr.conn) if o["signal_id"] == sid}


def _audits(mgr: ExecutionManager) -> list[str]:
    return [r[0] for r in mgr.conn.execute("SELECT action FROM risk_audit").fetchall()]


# -- debounce ------------------------------------------------------------------------------


def test_one_closed_poll_is_not_enough_two_are(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad, mirror, clock, mtb, sent = env
    _open(mgr)
    assert mirror.observe(_closed())["action"] == "watching"
    mirror.tick()  # same cycle: no lookup yet, no close
    assert "create_order" not in ad.names() and mtb.calls == 0
    clock.advance(15)
    mtb.status["s1"] = "closed"
    out = mirror.tick()  # next poll: explicit re-check confirms -> close
    assert out["lookups"] == 1
    assert out["closes"][0]["action"] == "closed"
    names = ad.names()
    assert names.index("create_order") < names.index("cancel_order")
    close = ad.creates()[0]
    assert close["type"] == "market" and close["reduce_only"] is True and close["amount"] == 1.0
    assert _legs(mgr, "s1") == set()
    assert get_row(mgr.conn, "s1")["state"] == "done"
    assert "mirrored_source_close" in _audits(mgr)
    assert sent and "s1" in sent[0]
    assert not storage.is_position_open(storage.get_position(mgr.conn, "s1"))


def test_same_response_twice_does_not_double_count(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad, mirror, clock, mtb, sent = env
    _open(mgr)
    mirror.observe(_closed())
    mirror.observe(_closed())  # inclusive watermark re-delivery in the same cycle
    assert get_row(mgr.conn, "s1")["confirmations"] == 1
    clock.advance(15)
    # Second confirmation must come from GET /ext/signals/{id}, not another list poll.
    assert mirror.observe(_closed())["action"] == "watching"
    assert get_row(mgr.conn, "s1")["confirmations"] == 1
    mtb.status["s1"] = "closed"
    out = mirror.tick()
    assert out["lookups"] == 1
    assert out["closes"][0]["action"] == "closed"


def test_reopen_on_site_resets_the_count(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad, mirror, clock, mtb, sent = env
    _open(mgr)
    mirror.observe(_closed())
    clock.advance(15)
    mtb.status["s1"] = "partial"  # TP1 hit, still running on the site
    mirror.tick()
    assert get_row(mgr.conn, "s1")["state"] == "reopened"
    assert "create_order" not in ad.names()
    assert not is_site_closed(mgr.conn, "s1")
    clock.advance(15)
    assert mirror.observe(_closed())["confirmations"] == 1


def test_confirm_polls_one_does_not_close_without_second_poll(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.chdir(tmp_path)
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    clock = Clock()
    ad = FakeAdapter()
    mgr = ExecutionManager(_cfg(tmp_path, close_confirm_polls=1), ad, conn)
    mgr.start()
    _open(mgr)
    mtb = FakeMtb()
    mtb.status["s1"] = "closed"
    mirror = SiteCloseMirror(mgr, client=mtb, clock=clock)
    assert mirror.observe(_closed())["action"] == "watching"
    out = mirror.tick()
    assert not out["closes"]
    clock.advance(15)
    # confirm_polls floor is 2 unless dry-run; GET provides the second confirmation.
    assert mirror.tick()["closes"][0]["action"] == "closed"


# -- outage / missing ------------------------------------------------------------------------


def test_api_outage_is_never_a_close(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad, mirror, clock, mtb, sent = env
    _open(mgr)
    mirror.observe(_closed())
    mtb.fail = True
    for _ in range(4):
        clock.advance(15)
        mirror.tick()
    assert "create_order" not in ad.names()
    assert _legs(mgr, "s1") == {"sl", "tp1"}
    row = get_row(mgr.conn, "s1")
    assert row["state"] == "watching" and row["lookup_failures"] >= 1
    assert mtb.calls < 4  # backoff: not one lookup per tick


def test_missing_from_open_list_is_not_a_close(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad, mirror, clock, mtb, sent = env
    _open(mgr)
    assert mirror.observe_missing("s1")["action"] == "watching"
    assert not is_site_closed(mgr.conn, "s1")
    clock.advance(15)
    mirror.tick()  # API says still open
    assert get_row(mgr.conn, "s1")["state"] == "reopened"
    assert "create_order" not in ad.names()


def test_missing_then_explicit_closed_twice_closes(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad, mirror, clock, mtb, sent = env
    _open(mgr)
    mirror.observe_missing("s1")
    mtb.status["s1"] = "closed"
    mirror.tick()
    assert get_row(mgr.conn, "s1")["confirmations"] == 1
    assert "create_order" not in ad.names()
    clock.advance(15)
    mirror.tick()
    assert get_row(mgr.conn, "s1")["state"] == "done"
    assert ad.creates()[0]["amount"] == 1.0


def test_poller_disappearance_routes_to_watch_not_close(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad, mirror, clock, mtb, sent = env
    _open(mgr)
    storage.upsert_processed(
        mgr.conn,
        signal_id="s1",
        status="open",
        raw_hash="h",
        skip_reason=None,
        symbol="BTCUSDT",
        side="long",
    )
    mtb.pages = [SignalListPage(items=[], raw_items=[], has_more=False)]
    mtb.status["s1"] = "open"
    events: list[Any] = []
    poller = SignalPoller(mtb, mgr.conn, mgr.config, on_event=events.append)  # type: ignore[arg-type]
    poller.poll_once(only_open=True)
    # Absence never infers a close; held row is verified via GET and stays open.
    assert not any(e.kind == "SignalDisappearedFromOpenList" for e in events)
    assert "create_order" not in ad.names()
    assert _legs(mgr, "s1") == {"sl", "tp1"}
    assert storage.is_position_open(storage.get_position(mgr.conn, "s1"))


# -- per signal / idempotent --------------------------------------------------------------


def test_netted_symbol_only_reduces_that_signal(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad, mirror, clock, mtb, sent = env
    _open(mgr, "s1", qty=1.0)
    _open(mgr, "s2", qty=2.0)
    ad.position = {"contracts": 3.0, "side": "long"}
    mirror.observe(_closed("s1"))
    clock.advance(15)
    mtb.status["s1"] = "closed"
    mirror.tick()
    assert [c["amount"] for c in ad.creates()] == [1.0]
    assert _legs(mgr, "s2") == {"sl", "tp1"}
    assert storage.is_position_open(storage.get_position(mgr.conn, "s2"))
    assert all(c[1]["cid"] in (None, "s1-sl", "s1-tp1") for c in ad.calls if c[0] == "cancel_order")


def test_idempotent_across_restart(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad, mirror, clock, mtb, sent = env
    _open(mgr)
    mirror.observe(_closed())
    # restart between the two polls: state is persisted
    mirror2 = SiteCloseMirror(mgr, client=mtb, clock=clock)
    clock.advance(15)
    mtb.status["s1"] = "closed"
    assert mirror2.tick()["closes"][0]["action"] == "closed"
    n = len(ad.creates())
    mirror3 = SiteCloseMirror(mgr, client=mtb, clock=clock)
    clock.advance(15)
    assert mirror3.observe(_closed())["action"] == "already_done"
    mirror3.tick()
    assert len(ad.creates()) == n == 1


# -- entries -----------------------------------------------------------------------------------


def test_resting_entry_is_cancelled(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad, mirror, clock, mtb, sent = env
    storage.upsert_order(
        mgr.conn,
        client_order_id="s1-entry",
        exchange_order_id="e1",
        signal_id="s1",
        leg="entry",
        symbol="BTC/USDT",
        side="buy",
        status="open",
        qty=1.0,
        filled=0.0,
        price=99.0,
    )
    # cancelled/expired are not mirrored closes; manager cancels resting entries.
    assert mirror.observe(_closed("s1", status="cancelled", reason="manual"))["action"] == (
        "deferred_cancel_or_expire"
    )
    out = mgr.handle_site_cancel_or_expire(_closed("s1", status="cancelled", reason="manual"))
    assert out.get("action") == "cancel_pending"
    assert "cancel_order" in ad.names()
    assert "create_order" not in ad.names()
    assert not storage.list_open_orders(mgr.conn)


def test_closed_before_entry_is_never_entered(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad, mirror, clock, mtb, sent = env
    assert mirror.observe(_closed("s9"))["action"] == "recorded_no_exposure"
    assert is_site_closed(mgr.conn, "s9")
    res = mgr.handle_signal_opened(_sig("s9"))
    assert res["ok"] is False and res["reason"] == "site_closed"
    res = mgr.handle_signal_opened(_sig("s10", status="expired"))
    assert res["ok"] is False and res["reason"] == "site_closed"
    assert "create_order" not in ad.names()


# -- failures / halt / config -----------------------------------------------------------------


def test_flatten_failure_keeps_protection_and_backs_off(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad, mirror, clock, mtb, sent = env
    _open(mgr)
    mirror.observe(_closed())
    clock.advance(15)
    mtb.status["s1"] = "closed"
    ad.fail_create = True
    out = mirror.tick()
    assert out["closes"][0]["action"] == "retry"
    assert _legs(mgr, "s1") == {"sl", "tp1"}
    assert "cancel_order" not in ad.names()
    assert "mirrored_source_close_retry" in _audits(mgr)
    clock.advance(10)
    mirror.tick()  # still in backoff: no new attempt
    assert len(ad.creates()) == 1
    clock.advance(25)
    ad.fail_create = False
    assert mirror.tick()["closes"][0]["action"] == "closed"
    assert len(ad.creates()) == 2
    cids = [c["client_order_id"] for c in ad.creates()]
    assert len(set(cids)) == 2 or cids[0] == cids[1]  # never crashes on retry id


def test_position_lookup_failure_retries_without_touching_orders(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad, mirror, clock, mtb, sent = env
    _open(mgr)
    mirror.observe(_closed())
    clock.advance(15)
    mtb.status["s1"] = "closed"
    ad.fail_position = True
    assert mirror.tick()["closes"][0]["action"] == "retry"
    assert "create_order" not in ad.names() and "cancel_order" not in ad.names()


def test_close_capped_to_venue_position(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad, mirror, clock, mtb, sent = env
    _open(mgr, qty=1.0)
    ad.position = {"contracts": 0.4, "side": "long"}  # TP filled, not seen locally yet
    mirror.observe(_closed())
    clock.advance(15)
    mtb.status["s1"] = "closed"
    mirror.tick()
    assert ad.creates()[0]["amount"] == pytest.approx(0.4)


def test_venue_already_flat_only_cancels_orders(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad, mirror, clock, mtb, sent = env
    _open(mgr)
    ad.position = None
    mirror.observe(_closed(reason="sl"))
    clock.advance(15)
    mtb.status["s1"] = "closed"
    mirror.tick()
    assert "create_order" not in ad.names()
    assert _legs(mgr, "s1") == set()
    assert get_row(mgr.conn, "s1")["state"] == "done"


def test_halt_does_not_block_mirror_close(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad, mirror, clock, mtb, sent = env
    _open(mgr)
    halt_new_entries(mgr.conn, actor="ali", source="dashboard")
    mgr._reload_entry_gates()
    mirror.observe(_closed())
    clock.advance(15)
    mtb.status["s1"] = "closed"
    assert mirror.tick()["closes"][0]["action"] == "closed"


def test_disabled_does_nothing(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.chdir(tmp_path)
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    ad = FakeAdapter()
    cfg = _cfg(tmp_path)
    cfg.exits.honor_site_close = False
    mgr = ExecutionManager(cfg, ad, conn)
    mgr.start()
    _open(mgr)
    clock = Clock()
    mirror = SiteCloseMirror(mgr, client=None, clock=clock)
    mirror.observe(_closed())
    clock.advance(15)
    mirror.observe(_closed(), confirm=True)
    mirror.tick()
    assert ad.calls == []


def test_dry_run_records_and_notifies_only(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.chdir(tmp_path)
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    ad = FakeAdapter()
    mgr = ExecutionManager(_cfg(tmp_path, close_dry_run=True), ad, conn)
    mgr.start()
    _open(mgr)
    clock = Clock()
    sent: list[str] = []
    mirror = SiteCloseMirror(mgr, client=None, notify=sent.append, clock=clock)
    mirror.observe(_closed())
    clock.advance(15)
    assert mirror.observe(_closed(), confirm=True)["action"] == "confirmed"
    assert mirror.tick()["closes"][0]["action"] == "dry_run"
    assert ad.calls == []
    assert _legs(mgr, "s1") == {"sl", "tp1"}
    assert "mirrored_source_close_dry_run" in _audits(mgr)
    assert sent and ("dry-run" in sent[0].lower() or "Dry-run" in sent[0])
    mirror.tick()
    assert len(sent) == 1


def test_get_signal_reads_live_envelope(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    client = MtbClient(base_url="https://example.invalid/api/v1", api_key="x")
    payload = {
        "ok": True,
        "server_time": "2026-12-02T09:00:00+00:00",
        "signal": {
            "id": "fc351a95",
            "symbol": "PEPE/USDT",
            "side": "short",
            "status": "closed",
            "closed_at": "2026-12-02T09:00:00+00:00",
            "close_reason": "tp",
            "entry": 1.0,
            "sl": 1.1,
            "tps": [],
        },
    }
    monkeypatch.setattr(client, "request", lambda *a, **k: payload)
    sig = client.get_signal("fc351a95")
    assert sig.id == "fc351a95" and sig.status == "closed" and sig.close_reason == "tp"
    client.close()
