"""Atlas frontend regressions: i18n and truthful presentation only."""

import pytest
from fastapi.testclient import TestClient

from signalpilot.config import default_config
from signalpilot.gui.app import create_app
from signalpilot.gui.i18n import SUPPORTED_LOCALES, parse_accept_language, t
from signalpilot.gui.risk_ux import risk_first_screen
from signalpilot.storage import db
from tests.gui_login_helpers import ensure_gui_password_and_login


def test_unsupported_language_and_zero_weight_are_not_selected():
    assert parse_accept_language("xx;q=1,de;q=.8,en;q=.5") == "de"
    assert parse_accept_language("ar;q=0,ko;q=.7") == "ko"
    assert parse_accept_language("fa;q=0.9.9,ja;q=.7") == "ja"


def test_missing_risk_snapshot_is_not_verified(tmp_path):
    conn = db.connect(tmp_path / "risk.db")
    db.init_schema(conn)
    db.upsert_position(
        conn,
        signal_id="paper-open",
        symbol="BTC/USDT",
        side="long",
        qty=1,
        entry_price=100,
        status="open",
        has_stop=True,
    )
    view = risk_first_screen(conn, cfg=default_config(), glance={}, balance={"amount": 1000})
    assert view["risk_known"] is False
    assert view["filled_exposure"] == 1
    db.insert_decision_snapshot(
        conn,
        signal_id="paper-open",
        equity_usdt=1000,
        budget_usdt=20,
        open_risk_usdt=5,
        pending_risk_usdt=1,
    )
    view = risk_first_screen(conn, cfg=default_config(), glance={}, balance={"amount": 1000})
    assert view["risk_known"] is True
    assert view["used_usdt"] == 6
    assert view["snapshot_at"]
    conn.close()


@pytest.mark.parametrize("lang", SUPPORTED_LOCALES)
def test_rendered_language_theme_and_known_state(tmp_path, monkeypatch, lang):
    monkeypatch.chdir(tmp_path)
    app = create_app(
        root=tmp_path,
        config_path=tmp_path / "local.yaml",
        env_path=tmp_path / ".env",
        data_dir=tmp_path / "data",
    )
    with TestClient(app) as c:
        ensure_gui_password_and_login(c, tmp_path / "data")
        c.cookies.set("lang", lang)
        c.cookies.set("theme", "light")
        c.get("/view/pro")
        page = c.get("/")
        assert page.status_code == 200
        assert f'lang="{lang}"' in page.text
        assert f'dir="{"rtl" if lang in ("ar", "fa") else "ltr"}"' in page.text
        assert "console.css?v=" in page.text
        assert t("atlas_orders_blocked", lang) in page.text
        assert t("atlas_feed_unverified", lang) in page.text
        assert page.text.count('id="main"') == 1
        assert page.text.count('id="session-pnl-chart"') == 1
