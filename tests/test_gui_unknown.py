"""Unconfirmed-orders page shows the stored error and a Review action."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from signalpilot.execution.reconcile_unknown import review_unknown_order
from signalpilot.execution.states import OrderState
from signalpilot.execution.transition import transition_order
from signalpilot.gui import routes as gui_routes
from signalpilot.gui.app import create_app
from signalpilot.gui.botctl import BotStatus
from signalpilot.gui.i18n import t
from signalpilot.storage import db as storage
from tests.gui_login_helpers import csrf_from_html, ensure_gui_password_and_login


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


def _seed_phantom(conn) -> None:
    storage.init_schema(conn)
    storage.upsert_order(
        conn,
        client_order_id="mtb38a42bcfentry0",
        exchange_order_id=None,
        signal_id="38a42bcf",
        leg="entry",
        symbol="ETHFI/USDT",
        side="buy",
        status="unknown",
        qty=19.214315,
        filled=0.0,
        price=1.23,
    )
    transition_order(
        conn,
        client_order_id="mtb38a42bcfentry0",
        from_state="submitting",
        to_state=OrderState.unknown,
        detail="KuCoin API 400100: Order size increment invalid",
    )


def test_unknown_page_shows_stored_error_and_review_button(
    gui_client: TestClient, gui_root: Path
) -> None:
    conn = storage.connect(gui_root / "data" / "signalpilot.db")
    _seed_phantom(conn)
    conn.close()

    page = gui_client.get("/system/unknown")
    assert page.status_code == 200
    html = page.text
    assert "mtb38a42bcfentry0" in html
    assert "38a42bcf" in html
    assert "KuCoin API 400100: Order size increment invalid" in html
    assert t("unknown_explain_no_exchange_id", "en") in html
    assert t("unknown_explain_filled_zero", "en") in html
    assert t("unknown_explain_not_on_exchange", "en") in html
    assert t("btn_review_unknown", "en") in html
    assert 'action="/system/unknown/review"' in html


def test_review_button_requires_csrf_and_updates_from_exchange(
    gui_client: TestClient, gui_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = storage.connect(gui_root / "data" / "signalpilot.db")
    _seed_phantom(conn)
    conn.close()

    class _Missing:
        def connect(self) -> None:
            return None

        def close(self) -> None:
            return None

        def fetch_order(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            return None

    monkeypatch.setattr(gui_routes, "create_adapter", lambda cfg, secrets: _Missing())
    monkeypatch.setattr("signalpilot.secrets.load_secrets", lambda **kwargs: object())

    page = gui_client.get("/system/unknown")
    token = csrf_from_html(page.text)
    denied = gui_client.post(
        "/system/unknown/review",
        data={"csrf_token": "bogus", "client_order_id": "mtb38a42bcfentry0"},
        follow_redirects=False,
    )
    assert denied.status_code == 303
    assert "csrf" in (denied.headers.get("location") or "")

    reviewed = gui_client.post(
        "/system/unknown/review",
        data={"csrf_token": token, "client_order_id": "mtb38a42bcfentry0"},
        follow_redirects=False,
    )
    assert reviewed.status_code == 303
    loc = reviewed.headers.get("location") or ""
    assert "flash=unknown_not_on_exchange" in loc
    conn = storage.connect(gui_root / "data" / "signalpilot.db")
    row = storage.get_order_by_client_id(conn, "mtb38a42bcfentry0")
    assert row is not None
    assert str(row["status"]).lower() == "rejected"
    assert float(row["filled"] or 0) == 0.0
    audit = conn.execute(
        "SELECT action FROM risk_audit WHERE action = 'unknown_order_review'"
    ).fetchall()
    assert audit
    conn.close()


def test_review_unknown_order_helper_does_not_invent_fills(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "rev.db")
    _seed_phantom(conn)

    class _Ad:
        def fetch_order(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            return None

    result = review_unknown_order(conn, _Ad(), "mtb38a42bcfentry0")
    assert result["ok"] is True
    assert result["outcome"] == "not_on_exchange"
    row = storage.get_order_by_client_id(conn, "mtb38a42bcfentry0")
    assert row is not None and str(row["status"]).lower() == "rejected"
    assert float(row["filled"] or 0) == 0.0
    assert storage.get_position(conn, "38a42bcf") is None
    conn.close()
