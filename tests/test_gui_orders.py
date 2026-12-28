"""Orders page shows history, explanations, and leftover flags without changing overview counts."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from signalpilot.execution.states import OrderState
from signalpilot.execution.transition import transition_order
from signalpilot.gui.app import create_app
from signalpilot.gui.botctl import BotStatus
from signalpilot.gui.i18n import t
from signalpilot.gui.orders_view import live_open_orders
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


def _seed(conn) -> None:
    storage.init_schema(conn)
    storage.upsert_order(
        conn,
        client_order_id="mtbleftsl1",
        exchange_order_id="ex-sl-1",
        signal_id="sigleft01",
        leg="sl",
        symbol="BTC/USDT",
        side="sell",
        status="open",
        qty=0.01,
        filled=0.0,
        price=40000.0,
        qty_decimal="0.01",
        price_decimal="40000",
    )
    storage.upsert_position(
        conn,
        signal_id="sigleft01",
        symbol="BTC/USDT",
        side="long",
        qty=0.0,
        entry_price=41000.0,
        status="closed",
        has_stop=True,
    )
    storage.upsert_order(
        conn,
        client_order_id="mtbreject1",
        exchange_order_id=None,
        signal_id="sigrej01",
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
        client_order_id="mtbreject1",
        from_state="submitting",
        to_state=OrderState.rejected,
        detail="KuCoin API 200004: Balance insufficient!",
    )
    storage.upsert_order(
        conn,
        client_order_id="mtbclosed1",
        exchange_order_id="ex-cl-1",
        signal_id="sigcl01",
        leg="entry",
        symbol="ETH/USDT",
        side="buy",
        status="closed",
        qty=1.0,
        filled=1.0,
        price=2500.0,
    )


def test_orders_page_renders_rich_fields_and_leftover(
    gui_client: TestClient, gui_root: Path
) -> None:
    conn = storage.connect(gui_root / "data" / "signalpilot.db")
    _seed(conn)
    conn.close()

    page = gui_client.get("/system/orders")
    assert page.status_code == 200
    html = page.text
    assert t("app_title", "en") in html
    assert "sp-order-list" in html
    assert "DOGE/USDT" in html
    assert "BTC/USDT" in html
    assert t("order_explain_leftover", "en") in html
    assert t("order_explain_insufficient_balance", "en") in html
    assert t("order_badge_leftover", "en") in html
    assert "KuCoin API 200004: Balance insufficient!" in html


def test_orders_filter_rejected(gui_client: TestClient, gui_root: Path) -> None:
    conn = storage.connect(gui_root / "data" / "signalpilot.db")
    _seed(conn)
    conn.close()

    page = gui_client.get("/system/orders?filter=rejected")
    assert page.status_code == 200
    assert "mtbreject1" in page.text
    assert "mtbleftsl1" not in page.text


def test_orders_closed_history_visible(gui_client: TestClient, gui_root: Path) -> None:
    conn = storage.connect(gui_root / "data" / "signalpilot.db")
    _seed(conn)
    conn.close()

    page = gui_client.get("/system/orders?filter=closed")
    assert page.status_code == 200
    assert "mtbclosed1" in page.text


def test_overview_open_order_count_unchanged(gui_client: TestClient, gui_root: Path) -> None:
    conn = storage.connect(gui_root / "data" / "signalpilot.db")
    _seed(conn)
    open_count = len(storage.list_open_orders(conn))
    live_count = len(live_open_orders(conn))
    conn.close()
    assert open_count == 1
    assert live_count == 0

    partial = gui_client.get("/partials/status")
    assert partial.status_code == 200
    assert "mtbreject1" not in partial.text
    assert t("order_explain_leftover", "en") not in partial.text


def test_partial_fill_uses_filled_not_qty_decimal() -> None:
    from signalpilot.gui.orders_view import reason_keys

    key, vars_ = reason_keys(
        {
            "status": "closed",
            "filled": 10.0,
            "qty": 48.623,
            "qty_decimal": "48.623",
            "signal_id": "abc",
        },
        detail=None,
        is_leftover=False,
    )
    assert key == "order_explain_partial_fill"
    assert vars_["filled"] == "10"  # display-normalized (no float noise)
    assert vars_["qty"] == "48.623"
