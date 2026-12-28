# ruff: noqa: E501
"""Exchange PnL matching, summaries, and GUI partial helpers."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from signalpilot.analytics import exchange_pnl as epn
from signalpilot.gui.app import create_app
from signalpilot.gui.history_view import closed_positions_page
from signalpilot.storage import db as storage
from tests.gui_login_helpers import ensure_gui_password_and_login

_OPEN = ("open", "unprotected", "protected", "partially_closed")


def _mem() -> sqlite3.Connection:
    conn = storage.connect(":memory:")
    storage.init_schema(conn)
    epn.ensure_table(conn)
    return conn


def _pos(
    conn: sqlite3.Connection,
    sid: str,
    *,
    sym: str = "ADA/USDT",
    side: str = "long",
    status: str = "closed",
    updated_at: str,
) -> None:
    conn.execute(
        "INSERT INTO positions(signal_id,symbol,side,qty,entry_price,status,has_stop,updated_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (sid, sym, side, 0.0, 1.0, status, 0, updated_at),
    )


def _exch(
    conn: sqlite3.Connection,
    *,
    close_id: str,
    sym: str,
    side: str,
    close_ms: int,
    pnl: float = 0.1,
) -> None:
    conn.execute(
        """
        INSERT INTO exchange_closed_positions (
            close_id, symbol, venue_symbol, side, pnl, trade_fee, funding_fee,
            open_price, close_price, open_time_ms, close_time_ms, signal_id,
            match_delta_s, synced_at
        ) VALUES (?, ?, ?, ?, ?, 0, 0, 1, 1, ?, ?, NULL, NULL, 't')
        """,
        (close_id, sym, "ADAUSDTM", side, pnl, close_ms - 1000, close_ms),
    )


def _ms(iso: str) -> int:
    return int(datetime.fromisoformat(iso).timestamp() * 1000)


def test_match_nearest_one_to_one_same_symbol() -> None:
    conn = _mem()
    ts_a = "2026-12-01T10:00:00+00:00"
    ts_b = "2026-12-01T10:01:00+00:00"
    _pos(conn, "a", updated_at=ts_a)
    _pos(conn, "b", updated_at=ts_b)
    _exch(conn, close_id="e1", sym="ADA/USDT", side="LONG", close_ms=_ms(ts_a) + 5_000)
    _exch(conn, close_id="e2", sym="ADA/USDT", side="LONG", close_ms=_ms(ts_b) + 2_000)
    epn.match(conn, window_s=90)
    rows = {
        r["signal_id"]: r["close_id"]
        for r in conn.execute(
            "SELECT signal_id, close_id FROM exchange_closed_positions WHERE signal_id IS NOT NULL"
        ).fetchall()
    }
    assert len(rows) == 2
    assert set(rows) == {"a", "b"}


def test_match_skips_ambiguous_outside_window() -> None:
    conn = _mem()
    _pos(conn, "only", updated_at="2026-12-01T10:00:00+00:00")
    _exch(conn, close_id="far", sym="ADA/USDT", side="LONG", close_ms=1_704_100_000_000)
    assert epn.match(conn, window_s=10) == 0


def test_realized_summary_week_boundary_and_series() -> None:
    conn = _mem()
    monday = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
    before_week = int(datetime(2026, 12, 6, 12, 0, tzinfo=UTC).timestamp() * 1000)
    in_week = int(monday.timestamp() * 1000)
    conn.execute("UPDATE exchange_pnl_meta SET last_sync_at='x' WHERE id=1")
    conn.execute(
        """
        INSERT INTO exchange_closed_positions (
            close_id, symbol, venue_symbol, side, pnl, trade_fee, funding_fee,
            open_price, close_price, open_time_ms, close_time_ms, signal_id,
            match_delta_s, synced_at
        ) VALUES ('c1','ADA/USDT','ADAUSDTM','LONG',1.0,0,0,1,1,0,?, 's1',0,'t'),
                 ('c2','ADA/USDT','ADAUSDTM','LONG',-0.5,0,0,1,1,0,?, 's2',0,'t')
        """,
        (before_week, in_week),
    )
    conn.commit()
    sm = epn.realized_summary(conn, now=monday)
    assert sm["synced"] is True
    assert sm["n"] == 2
    assert sm["wins"] == 1 and sm["losses"] == 1
    assert sm["week_n"] == 1
    assert len(sm["series"]) == 2
    assert sm["daily"][-1]["date"] == "2026-12-07"


def test_tp_stats_counts_tp_legs() -> None:
    conn = _mem()
    _pos(conn, "p1", status="closed", updated_at="2026-12-01T10:00:00+00:00")
    conn.execute(
        "INSERT INTO orders(client_order_id,signal_id,leg,symbol,side,status,qty,filled,price,"
        "created_at,updated_at) VALUES ('e','p1','entry','ADA/USDT','buy','filled',1,1,1,'t','t'),"
        "('t1','p1','tp1','ADA/USDT','sell','filled',1,1,1,'t','t'),"
        "('t2','p1','tp2','ADA/USDT','sell','open',1,0,1,'t','t')"
    )
    conn.commit()
    stats = epn.tp_stats(conn)
    assert stats["tp_fills"] == 1
    assert stats["positions_closed_filled"] == 1
    assert stats["positions_with_tp"] == 1
    assert stats["tp_hit_rate"] == 100.0


def test_history_row_unmatched_renders_em_dash() -> None:
    conn = _mem()
    _pos(conn, "sigX", updated_at="2026-12-01T10:00:00+00:00")
    conn.execute(
        "INSERT INTO orders(client_order_id,signal_id,leg,symbol,side,status,qty,filled,price,"
        "created_at,updated_at) VALUES ('en','sigX','entry','WIF/USDT','buy','filled',1,2,1,'t','t')"
    )
    conn.commit()
    row = closed_positions_page(conn)["history_rows"][0]
    assert row["exchange_pnl"] is None


class _FakeAdapter:
    def __init__(self, positions: list[dict]) -> None:
        self._positions = positions

    def connect(self) -> None:
        return None

    def close(self) -> None:
        return None

    def _request(self, method: str, path: str, params: dict | None = None):  # noqa: ANN001
        if path.endswith("positions"):
            return self._positions
        return {"items": [], "totalPage": 1}


@pytest.fixture
def gui_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIGNALPILOT_ENV_FILE", "")
    monkeypatch.setenv("SIGNALPILOT_DISABLE_PNL_SYNC", "1")
    (tmp_path / "configs").mkdir()
    (tmp_path / "data").mkdir()
    cfg_text = """
mode: live
exchange:
  name: kucoin
  market_type: usdt_swap
data_dir: data
"""
    (tmp_path / "configs" / "local.yaml").write_text(cfg_text, encoding="utf-8")
    app = create_app(
        host="127.0.0.1",
        root=tmp_path,
        config_path=tmp_path / "configs" / "local.yaml",
        env_path=tmp_path / ".env",
        data_dir=tmp_path / "data",
        default_lang="en",
    )
    client = TestClient(app)
    ensure_gui_password_and_login(client, tmp_path / "data")
    conn = storage.connect(tmp_path / "data" / "signalpilot.db")
    storage.init_schema(conn)
    conn.execute(
        "INSERT INTO positions(signal_id,symbol,side,qty,entry_price,status,has_stop,updated_at) "
        "VALUES ('live1','BTC/USDT','long',1,1,'open',1,'2026-12-01T10:00:00+00:00')"
    )
    conn.commit()
    conn.close()
    return client


def test_positions_live_pnl_partial_oob(
    gui_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeAdapter(
        [
            {
                "symbol": "XBTUSDTM",
                "unrealisedPnl": "0.5",
                "markPrice": "90000",
                "isOpen": True,
            }
        ]
    )

    def _mk(_cfg, _secrets):  # noqa: ANN001
        return fake

    monkeypatch.setattr("signalpilot.gui.routes.create_adapter", _mk)
    monkeypatch.setattr("signalpilot.gui.routes.load_secrets", lambda **_: object())
    r = gui_client.get("/partials/positions-live-pnl")
    assert r.status_code == 200
    assert 'id="upnl-live1"' in r.text
    assert 'hx-swap-oob="true"' in r.text
    assert 'id="upnl-total"' in r.text
    assert "+0.5000 USDT" in r.text


def test_wide_pass_only_accepts_unambiguous_pairs() -> None:
    import sqlite3

    from signalpilot.analytics import exchange_pnl as X

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE positions(signal_id TEXT, symbol TEXT, side TEXT, qty REAL, "
        "entry_price REAL, status TEXT, has_stop INTEGER, updated_at TEXT)"
    )
    X.ensure_table(conn)
    rows = [
        ("a", "INJ/USDT", "long", "2026-12-04T22:49:40+00:00"),  # 100s after close
        ("b", "SOL/USDT", "long", "2026-12-04T22:49:40+00:00"),  # two SOL closes -> ambiguous
    ]
    for sid, sym, side, ts in rows:
        conn.execute("INSERT INTO positions VALUES (?,?,?,0,1,'closed',0,?)", (sid, sym, side, ts))
    base = X._iso_to_ms("2026-12-04T22:48:00+00:00")
    for cid, sym, off in (
        ("c1", "INJ/USDT", 0),
        ("c2", "SOL/USDT", 0),
        ("c3", "SOL/USDT", 200_000),
    ):
        conn.execute(
            "INSERT INTO exchange_closed_positions(close_id, symbol, side, pnl, close_time_ms) "
            "VALUES (?,?,?,?,?)",
            (cid, sym, "LONG", 1.0, base + off),
        )
    X.match(conn)
    got = {
        r[0]: r[1]
        for r in conn.execute("SELECT close_id, signal_id FROM exchange_closed_positions")
    }
    assert got["c1"] == "a"
    assert got["c2"] is None and got["c3"] is None
