"""Close-mirror safety regressions (no blind closes)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from signalpilot.config import load_config
from signalpilot.execution.close_mirror import SiteCloseMirror, get_row
from signalpilot.execution.manager import ExecutionManager
from signalpilot.signals.models import NormalizedSignal
from signalpilot.storage import db as storage
from tests.test_close_mirror import Clock, FakeAdapter, _open, _sig


def _closed(sid: str = "s1", status: str = "closed", reason: str = "tp") -> NormalizedSignal:
    return _sig(
        sid,
        status=status,
        close_reason=reason,
        closed_at=datetime.now(UTC),
    )


class FailMtb:
    def get_signal(self, sid: str) -> NormalizedSignal:  # noqa: ARG002
        raise RuntimeError("cloudflare 503")


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    monkeypatch.chdir(tmp_path)
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    clock = Clock()
    ad = FakeAdapter()
    cfg = load_config(
        overrides={
            "mode": "paper",
            "data_dir": str(tmp_path / "data"),
            "exchange": {"market_type": "usdt_swap"},
            "exits": {"honor_site_close": True, "close_confirm_polls": 2},
            "recovery": {"block_entries_until_reconciled": False},
        }
    )
    mgr = ExecutionManager(cfg, ad, conn)
    mgr.start()
    mtb = FailMtb()
    mirror = SiteCloseMirror(mgr, client=mtb, clock=clock)  # type: ignore[arg-type]
    return mgr, ad, mirror, clock, mtb


def test_missing_from_open_list_never_closes(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad, mirror, clock, _mtb = env
    _open(mgr)
    assert mirror.observe_missing("s1")["action"] == "watching"
    clock.advance(15)
    mirror.tick()
    assert "create_order" not in ad.names()


def test_one_terminal_fetch_does_not_close(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad, mirror, clock, _mtb = env
    _open(mgr)
    assert mirror.observe(_closed())["action"] == "watching"
    mirror.tick()
    assert not ad.creates()
    assert get_row(mgr.conn, "s1")["confirmations"] == 1


def test_api_error_between_two_fetches_does_not_confirm(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad, mirror, clock, _mtb = env
    _open(mgr)
    mirror.observe_missing("s1")
    mirror.tick()  # lookup fails
    clock.advance(15)
    mirror.observe(_closed())
    assert get_row(mgr.conn, "s1")["state"] != "confirmed"
    assert "create_order" not in ad.names()


def test_stream_once_then_get_confirms_close(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad, mirror, clock, _mtb = env
    _open(mgr)
    mirror.observe(_closed())
    clock.advance(20)

    class _Ok:
        def get_signal(self, sid: str):  # type: ignore[no-untyped-def]
            return _closed(sid)

    mirror.client = _Ok()  # type: ignore[assignment]
    assert mirror.tick()["closes"][0]["action"] == "closed"
    assert ad.creates()


def test_get_says_open_does_not_close(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad, mirror, clock, _mtb = env
    _open(mgr)
    mirror.observe(_closed())
    clock.advance(20)

    class _Open:
        def get_signal(self, sid: str):  # type: ignore[no-untyped-def]
            return _sig(sid, status="open")

    mirror.client = _Open()  # type: ignore[assignment]
    mirror.tick()
    assert not ad.creates()
    assert get_row(mgr.conn, "s1")["state"] == "reopened"


def test_get_errors_retries_no_close(env) -> None:  # type: ignore[no-untyped-def]
    mgr, ad, mirror, clock, mtb = env
    _open(mgr)
    mirror.observe(_closed())
    clock.advance(20)
    mirror.tick()  # FailMtb raises
    assert not ad.creates()
    row = get_row(mgr.conn, "s1")
    assert row["state"] == "watching"
    assert int(row["lookup_failures"] or 0) >= 1
