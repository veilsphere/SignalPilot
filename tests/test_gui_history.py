# ruff: noqa: E501
"""Positions history / queue / transitions views: pagination, no duplicated rows, no duplicate nav."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from signalpilot.gui.app import create_app
from signalpilot.gui.botctl import BotStatus
from signalpilot.gui.history_view import (
    closed_positions_page,
    queue_signal_counts,
    transitions_page,
)
from signalpilot.storage import db as storage
from tests.gui_login_helpers import ensure_gui_password_and_login


def _mem() -> sqlite3.Connection:
    conn = storage.connect(":memory:")
    storage.init_schema(conn)
    return conn


def _pos(conn, sid: str, status: str = "closed", ts: str = "2026-12-01T10:00:00+00:00") -> None:
    conn.execute(
        "INSERT INTO positions(signal_id,symbol,side,qty,entry_price,status,has_stop,updated_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (sid, "WIF/USDT", "short", 0.0, 1.0, status, 0, ts),
    )


def _order(conn, cid: str, sid: str, leg: str, filled: float = 0.0) -> None:
    conn.execute(
        "INSERT INTO orders(client_order_id,signal_id,leg,symbol,side,status,qty,filled,price,"
        "created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            cid,
            sid,
            leg,
            "WIF/USDT",
            "sell",
            "open",
            10,
            filled,
            1.0,
            "2026-12-01T09:00:00+00:00",
            "2026-12-01T09:00:00+00:00",
        ),
    )


def test_history_one_row_per_signal_even_with_many_legs() -> None:
    conn = _mem()
    _pos(conn, "sigA")
    for i, leg in enumerate(("entry", "sl", "tp1", "tp2", "tp3")):
        _order(conn, f"c{i}", "sigA", leg, filled=10.0 if leg == "entry" else 0.0)
    _pos(conn, "sigB")  # no orders at all -> never filled
    _pos(conn, "sigOpen", status="open")
    out = closed_positions_page(conn)
    ids = [r["signal_id"] for r in out["history_rows"]]
    assert sorted(ids) == ["sigA", "sigB"]
    assert out["history_total"] == 2
    by = {r["signal_id"]: r for r in out["history_rows"]}
    assert by["sigA"]["never_filled"] is False
    assert by["sigB"]["never_filled"] is True


def test_history_is_paginated_newest_first() -> None:
    conn = _mem()
    for i in range(25):
        _pos(conn, f"s{i:02d}", ts=f"2026-12-01T10:{i:02d}:00+00:00")
    p1 = closed_positions_page(conn, page=1, page_size=10)
    p3 = closed_positions_page(conn, page=3, page_size=10)
    assert [r["signal_id"] for r in p1["history_rows"]][:2] == ["s24", "s23"]
    assert len(p1["history_rows"]) == 10
    assert len(p3["history_rows"]) == 5
    assert p1["history_total"] == 25


def test_queue_counts_show_distinct_signals() -> None:
    conn = _mem()
    for i in range(5):
        conn.execute(
            "INSERT INTO signal_queue(signal_id,idempotency_key,payload_json,status,received_at,updated_at) "
            "VALUES ('sigX',?,'{}','rejected','t','t')",
            (f"sigX:{i}",),
        )
    rows = {r["status"]: r for r in queue_signal_counts(conn)}
    assert rows["rejected"]["n"] == 5
    assert rows["rejected"]["signals"] == 1


def test_transitions_filter_and_collapse_repeats() -> None:
    conn = _mem()
    for i in range(4):
        conn.execute(
            "INSERT INTO state_transitions(entity_type,entity_id,from_state,to_state,detail,created_at) "
            "VALUES ('order','o1','submitting','rejected','Insufficient',?)",
            (f"2026-12-01T10:0{i}:00+00:00",),
        )
    conn.execute(
        "INSERT INTO state_transitions(entity_type,entity_id,from_state,to_state,detail,created_at) "
        "VALUES ('regime','r','a','b','x','2026-12-01T11:00:00+00:00')"
    )
    allr = transitions_page(conn)
    assert len(allr["rows"]) == 2  # newest regime row + 4 identical collapsed into one
    assert allr["rows"][0]["entity_type"] == "regime"
    assert allr["rows"][1]["repeat"] == 4
    only = transitions_page(conn, entity="order")
    assert only["entity_filter"] == "order"
    assert [r["entity_type"] for r in only["rows"]] == ["order"]
    assert transitions_page(conn, entity="bogus")["entity_filter"] == "all"


@pytest.fixture
def gui_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIGNALPILOT_ENV_FILE", "")
    (tmp_path / "configs").mkdir()
    (tmp_path / "data").mkdir()
    monkeypatch.setattr(
        "signalpilot.gui.botctl.BotController.status",
        lambda self: BotStatus(running=False, pid=None),
    )
    app = create_app(
        host="127.0.0.1",
        root=tmp_path,
        config_path=tmp_path / "configs" / "local.yaml",
        env_path=tmp_path / ".env",
        data_dir=tmp_path / "data",
        default_lang="en",
    )
    with TestClient(app) as c:
        ensure_gui_password_and_login(c, tmp_path / "data")
        conn = storage.connect(tmp_path / "data" / "signalpilot.db")
        storage.init_schema(conn)
        _pos(conn, "sigHist1")
        conn.commit()
        conn.close()
        yield c


def test_history_tab_and_pages_render(gui_client: TestClient) -> None:
    r = gui_client.get("/system/positions?tab=history")
    assert r.status_code == 200
    assert "sigHist1"[:8] in r.text
    assert gui_client.get("/system/positions?tab=history&page=999").status_code == 200
    assert gui_client.get("/system/transitions?entity=nope").status_code == 200
    assert gui_client.get("/system/queue").status_code == 200


def test_sidebar_has_no_duplicate_links(gui_client: TestClient) -> None:
    html = gui_client.get("/").text
    nav = html.split('<nav class="side-nav', 1)[1].split("</nav>", 1)[0]
    hrefs = re.findall(r'class="side-link[^"]*"[^>]*href="([^"]+)"', nav)
    assert hrefs, "sidebar links not found"
    assert len(hrefs) == len(set(hrefs)), f"duplicate sidebar targets: {hrefs}"
