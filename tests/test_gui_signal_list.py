"""Pro overview and /system/signals render the enriched signal list."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from signalpilot.config import default_config
from signalpilot.gui.configio import mark_setup_complete, save_app_config
from signalpilot.gui.app import create_app
from signalpilot.gui.i18n import t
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
def client(gui_root: Path) -> Iterator[TestClient]:
    cfg = mark_setup_complete(default_config())
    save_app_config(cfg, gui_root / "configs" / "local.yaml")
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


def _seed_signal(gui_root: Path) -> None:
    db_path = gui_root / "data" / "signalpilot.db"
    conn = storage.connect(db_path)
    storage.init_schema(conn)
    storage.upsert_processed(
        conn,
        signal_id="sig-btc",
        status="open",
        raw_hash="abc",
        skip_reason="too_old",
        symbol="BTC/USDT",
        side="long",
        now_iso="2026-11-30T10:00:00+00:00",
    )
    payload = (
        '{"id":"sig-btc","symbol":"BTC/USDT","side":"long","status":"open",'
        '"exchange":"kucoin","entry":87000,"sl":85000,'
        '"tps":[{"price":90000}],"raw":{"id":"sig-btc"}}'
    )
    storage.enqueue_signal(
        conn,
        signal_id="sig-btc",
        idempotency_key="sig-btc:abc",
        payload_json=payload,
    )
    conn.close()


def test_system_signals_shows_icon_and_complete_fields(client: TestClient, gui_root: Path) -> None:
    _seed_signal(gui_root)
    client.get("/view/pro", follow_redirects=True)
    page = client.get("/system/signals")
    assert page.status_code == 200
    html = page.text
    assert "BTC/USDT" in html
    assert '/static/icons/crypto/btc.svg' in html
    assert t("signal_outcome_skipped", "en") in html
    assert t("skip_reason_too_old", "en") in html
    assert t("col_entry", "en") in html
    assert "87000" in html
    assert t("signal_field_sl", "en") in html
    assert "85000" in html
    assert "90000" in html
    assert "sig-btc" in html
    assert "http://cryptoicons.co" not in html
    assert "cdn." not in html.lower()


def test_pro_overview_signal_list_uses_local_icons(client: TestClient, gui_root: Path) -> None:
    _seed_signal(gui_root)
    client.get("/view/pro", follow_redirects=True)
    page = client.get("/")
    assert page.status_code == 200
    html = page.text
    assert "sp-pro-shell" in html
    assert "BTC/USDT" in html
    assert '/static/icons/crypto/btc.svg' in html
    assert t("signal_outcome_skipped", "en") in html
    assert "sp-sig-row" in html
    assert "sparkline" not in html.lower()


def test_static_icon_is_served_locally(client: TestClient) -> None:
    r = client.get("/static/icons/crypto/btc.svg")
    assert r.status_code == 200
    assert "svg" in r.headers.get("content-type", "")
    generic = client.get("/static/icons/crypto/generic.svg")
    assert generic.status_code == 200
