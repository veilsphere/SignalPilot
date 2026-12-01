"""Server-side pagination for signals, orders, and transitions list pages."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from signalpilot.config import default_config
from signalpilot.execution.states import OrderState
from signalpilot.execution.transition import transition_order
from signalpilot.gui.account_feed import SIGNALS_PAGE_SIZE
from signalpilot.gui.app import create_app
from signalpilot.gui.botctl import BotStatus
from signalpilot.gui.configio import mark_setup_complete, save_app_config
from signalpilot.gui.i18n import t
from signalpilot.gui.orders_view import ORDERS_PAGE_SIZE
from signalpilot.storage import db as storage
from tests.gui_login_helpers import ensure_gui_password_and_login


@pytest.fixture
def gui_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIGNALPILOT_ENV_FILE", "")
    (tmp_path / "configs").mkdir()
    (tmp_path / "data").mkdir()
    return tmp_path


@pytest.fixture
def gui_client(gui_root: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    cfg = mark_setup_complete(default_config())
    save_app_config(cfg, gui_root / "configs" / "local.yaml")
    monkeypatch.setattr(
        "signalpilot.gui.botctl.BotController.status",
        lambda self: BotStatus(running=False, pid=None),
    )
    app = create_app(
        host="127.0.0.1",
        root=gui_root,
        config_path=gui_root / "configs" / "local.yaml",
        env_path=gui_root / ".env",
        data_dir=gui_root / "data",
        default_lang="en",
    )
    with TestClient(app) as c:
        ensure_gui_password_and_login(c, gui_root / "data")
        yield c


def _seed_many_signals(conn, n: int) -> None:
    storage.init_schema(conn)
    for i in range(n):
        sid = f"sig-page-{i:03d}"
        storage.upsert_processed(
            conn,
            signal_id=sid,
            status="open",
            raw_hash=f"h{i}",
            skip_reason="too_old" if i % 3 == 0 else None,
            symbol="BTC/USDT",
            side="long",
            now_iso=f"2026-11-30T{12 + (i // 60):02d}:{i % 60:02d}:00+00:00",
        )


def test_signals_pages_are_disjoint_and_totals_cover_all(
    gui_client: TestClient, gui_root: Path
) -> None:
    conn = storage.connect(gui_root / "data" / "signalpilot.db")
    n = SIGNALS_PAGE_SIZE + 5
    _seed_many_signals(conn, n)
    total = storage.count_processed_signals(conn)
    conn.close()
    assert total == n

    p1 = gui_client.get("/system/signals?page=1")
    p2 = gui_client.get("/system/signals?page=2")
    assert p1.status_code == 200
    assert p2.status_code == 200
    assert p1.text.count("sp-sig-row") == SIGNALS_PAGE_SIZE
    assert p2.text.count("sp-sig-row") == 5
    assert "sig-page-029" in p1.text
    assert "sig-page-029" not in p2.text
    assert "sig-page-000" in p2.text

    skipped_expected = sum(1 for i in range(n) if i % 3 == 0)
    assert f"{t('pro_summary_total', 'en')}" in p1.text
    assert str(total) in p1.text
    assert str(skipped_expected) in p1.text

    bad = gui_client.get("/system/signals?page=9999")
    assert bad.status_code == 200
    assert bad.text.count("sp-sig-row") == 5


def _seed_orders_page(conn) -> None:
    storage.init_schema(conn)
    for i in range(ORDERS_PAGE_SIZE + 3):
        storage.upsert_order(
            conn,
            client_order_id=f"mtb-hist-{i:03d}",
            exchange_order_id=f"ex-{i}",
            signal_id=f"sig-hist-{i:03d}",
            leg="entry",
            symbol="BTC/USDT",
            side="buy",
            status="closed",
            qty=1.0,
            filled=1.0,
            price=100.0 + i,
        )
    storage.upsert_order(
        conn,
        client_order_id="mtbreject-pg",
        exchange_order_id=None,
        signal_id="sigrej-pg",
        leg="entry",
        symbol="DOGE/USDT",
        side="buy",
        status="rejected",
        qty=1000.0,
        filled=0.0,
        price=0.1,
    )
    transition_order(
        conn,
        client_order_id="mtbreject-pg",
        from_state="submitting",
        to_state=OrderState.rejected,
        detail="balance low",
    )


def test_orders_filter_pagination_preserves_bucket(gui_client: TestClient, gui_root: Path) -> None:
    conn = storage.connect(gui_root / "data" / "signalpilot.db")
    _seed_orders_page(conn)
    for i in range(ORDERS_PAGE_SIZE + 2):
        storage.upsert_order(
            conn,
            client_order_id=f"mtbrej-{i:03d}",
            exchange_order_id=None,
            signal_id=f"sigrej-{i:03d}",
            leg="entry",
            symbol="DOGE/USDT",
            side="buy",
            status="rejected",
            qty=1.0,
            filled=0.0,
            price=0.1,
        )
    conn.close()

    page1 = gui_client.get("/system/orders?filter=rejected&page=1")
    page2 = gui_client.get("/system/orders?filter=rejected&page=2")
    assert page1.status_code == 200
    assert page2.status_code == 200
    assert "mtbreject-pg" in page1.text or "mtbreject-pg" in page2.text
    assert "mtb-hist-000" not in page1.text
    assert "mtb-hist-000" not in page2.text
    assert page1.text.count("sp-order-row") == ORDERS_PAGE_SIZE
    assert page2.text.count("sp-order-row") == 3

    closed_p1 = gui_client.get("/system/orders?filter=closed&page=1")
    closed_last = gui_client.get("/system/orders?filter=closed&page=2")
    assert closed_p1.status_code == 200
    assert closed_last.status_code == 200
    assert closed_p1.text.count("sp-order-row") == ORDERS_PAGE_SIZE
    assert closed_last.text.count("sp-order-row") == 3
    assert "of 28" in closed_last.text


def test_transitions_total_and_pages(gui_client: TestClient, gui_root: Path) -> None:
    conn = storage.connect(gui_root / "data" / "signalpilot.db")
    storage.init_schema(conn)
    for i in range(55):
        storage.append_state_transition(
            conn,
            entity_type="order",
            entity_id=f"o{i}",
            from_state="a",
            to_state="b",
            detail=f"d{i}",
        )
    total = storage.count_state_transitions(conn)
    conn.close()
    assert total == 55

    p1 = gui_client.get("/system/transitions?page=1")
    p2 = gui_client.get("/system/transitions?page=2")
    assert p1.status_code == 200
    assert p2.status_code == 200
    assert p1.text.count(">d") >= 50
    assert str(total) in p1.text
    assert "d54" in p1.text
    assert "d0" in p2.text


def test_nav_processed_signals_count_not_capped(gui_client: TestClient, gui_root: Path) -> None:
    conn = storage.connect(gui_root / "data" / "signalpilot.db")
    _seed_many_signals(conn, 60)
    conn.close()
    page = gui_client.get("/system/signals")
    assert page.status_code == 200
    assert '<span class="sp-nav-badge">60</span>' in page.text


def test_orders_history_beyond_former_150_cap(gui_client: TestClient, gui_root: Path) -> None:
    conn = storage.connect(gui_root / "data" / "signalpilot.db")
    storage.init_schema(conn)
    total = 160
    for i in range(total):
        storage.upsert_order(
            conn,
            client_order_id=f"mtb-old-{i:03d}",
            exchange_order_id=f"ex-old-{i}",
            signal_id=f"sig-old-{i:03d}",
            leg="entry",
            symbol="ETH/USDT",
            side="buy",
            status="closed",
            qty=1.0,
            filled=1.0,
            price=2000.0 + i,
        )
    for i in range(total):
        ts = f"2026-01-01T{i // 60:02d}:{i % 60:02d}:00+00:00"
        conn.execute(
            "UPDATE orders SET created_at = ?, updated_at = ? WHERE client_order_id = ?",
            (ts, ts, f"mtb-old-{i:03d}"),
        )
    conn.commit()
    conn.close()

    # 160 rows, page size 25 → page 7 has the oldest 10.
    last = gui_client.get("/system/orders?filter=closed&page=7")
    assert last.status_code == 200
    assert last.text.count("sp-order-row") == 10
    assert "mtb-old-000" in last.text
    assert "mtb-old-159" not in last.text
    assert "of 160" in last.text
