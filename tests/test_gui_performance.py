"""Performance page: real figures only, designed empty state, chart refresh hook."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from signalpilot.gui.app import create_app
from signalpilot.gui.i18n import t
from signalpilot.gui.performance_view import build_performance_view
from signalpilot.storage import db as storage
from signalpilot.storage.db import PersistedRiskState
from tests.gui_login_helpers import ensure_gui_password_and_login


@pytest.fixture
def gui_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIGNALPILOT_ENV_FILE", "")
    (tmp_path / "configs").mkdir()
    (tmp_path / "data").mkdir()
    return tmp_path


@pytest.fixture
def gui_client(gui_root: Path) -> TestClient:
    app = create_app(
        host="127.0.0.1",
        root=gui_root,
        config_path=gui_root / "configs" / "local.yaml",
        env_path=gui_root / ".env",
        data_dir=gui_root / "data",
        default_lang="en",
    )
    client = TestClient(app)
    ensure_gui_password_and_login(client, gui_root / "data")
    return client


def _db(root: Path):
    conn = storage.connect(root / "data" / "signalpilot.db")
    storage.init_schema(conn)
    return conn


def _seed_history(root: Path) -> None:
    conn = _db(root)
    storage.upsert_processed(
        conn, signal_id="taken-1", status="open", raw_hash="h1", symbol="AAA/USDT", side="buy"
    )
    storage.upsert_processed(
        conn, signal_id="taken-2", status="closed", raw_hash="h2", symbol="BBB/USDT", side="buy"
    )
    storage.upsert_processed(
        conn,
        signal_id="skipped-1",
        status="skipped",
        raw_hash="h3",
        skip_reason="filters",
        symbol="CCC/USDT",
        side="buy",
    )
    storage.upsert_order(
        conn,
        client_order_id="tp-1",
        exchange_order_id="x1",
        signal_id="taken-2",
        leg="tp",
        symbol="BBB/USDT",
        side="sell",
        status="filled",
        qty=1.0,
        filled=1.0,
        price=1.0,
    )
    storage.save_risk_state(
        conn,
        PersistedRiskState(
            killed=False,
            reason=None,
            equity_high_water=10250.0,
            session_realized_pnl=12.5,
            week_anchor_iso="2026-11-30",
            week_realized_pnl=-1.25,
        ),
    )
    conn.close()


def test_performance_view_omits_missing_fields(gui_root: Path) -> None:
    from signalpilot.gui.configio import load_app_config

    conn = _db(gui_root)
    cfg = load_app_config(None)
    view = build_performance_view(conn, cfg=cfg)
    conn.close()
    assert view.has_history is False
    assert view.session_pnl is None
    assert view.week_pnl is None
    assert view.week_anchor is None
    assert view.win_rate is None
    assert view.equity_high_water is None
    assert view.notional == 0.0
    assert view.signals_taken == 0


def test_performance_page_empty_state(gui_client: TestClient, gui_root: Path) -> None:
    gui_client.get("/view/pro", follow_redirects=True)
    _db(gui_root).close()
    response = gui_client.get("/system/performance")
    assert response.status_code == 200
    html = response.text
    assert "Internal Server Error" not in html
    assert t("perf_hero_empty_title", "en") in html
    assert t("perf_hero_empty_body", "en") in html
    assert t("perf_chart_empty", "en") in html
    assert t("perf_meaning_title", "en") in html
    assert t("intro_performance", "en") in html
    assert 'id="pnl-chart"' not in html
    assert "data-pnl-value=" not in html
    assert 'data-has-history="0"' in html
    assert 'hx-get="/partials/session-pnl"' in html
    # Visible-only refresh: no hidden-tab hx-trigger polling string.
    assert 'data-visible-refresh="1"' in html
    assert 'data-refresh-interval="60"' in html
    assert "12.5000" not in html
    assert "10250" not in html
    assert t("perf_week_pnl", "en") not in html
    assert t("results_signals_taken", "en") not in html


def test_performance_page_renders_stored_values(gui_client: TestClient, gui_root: Path) -> None:
    gui_client.get("/view/pro", follow_redirects=True)
    _seed_history(gui_root)
    response = gui_client.get("/system/performance")
    assert response.status_code == 200
    html = response.text
    assert "Internal Server Error" not in html
    assert t("perf_hero_empty_title", "en") not in html
    assert t("perf_session_pnl", "en") in html
    assert "12.5000" in html
    assert "-1.2500" in html
    assert "2026-11-30" in html
    assert "10250.0000" in html
    assert t("results_signals_taken", "en") in html
    assert ">2<" in html or "\n        2\n" in html
    assert "50.00%" in html
    assert 'id="pnl-chart"' in html
    assert 'data-has-history="1"' in html
    assert 'data-pnl-value="12.500000"' in html
    assert 'hx-get="/partials/session-pnl"' in html
    assert 'data-visible-refresh="1"' in html
    assert 'data-refresh-interval="60"' in html
    assert t("perf_chart_help", "en") in html
    assert t("perf_meaning_tp_rate", "en") in html
    assert 'name="csrf_token"' in html


def test_session_pnl_partial_empty_and_with_data(gui_client: TestClient, gui_root: Path) -> None:
    gui_client.get("/view/pro", follow_redirects=True)
    _db(gui_root).close()
    empty = gui_client.get("/partials/session-pnl")
    assert empty.status_code == 200
    assert "Internal Server Error" not in empty.text
    assert t("perf_chart_empty", "en") in empty.text
    assert 'id="pnl-chart"' not in empty.text
    assert "data-pnl-value=" not in empty.text
    assert 'hx-get="/partials/session-pnl"' in empty.text
    assert 'data-visible-refresh="1"' in empty.text
    assert 'data-refresh-interval="60"' in empty.text

    _seed_history(gui_root)
    filled = gui_client.get("/partials/session-pnl")
    assert filled.status_code == 200
    assert 'id="pnl-chart"' in filled.text
    assert 'data-pnl-value="12.500000"' in filled.text
    assert t("perf_chart_empty", "en") not in filled.text
    assert 'data-visible-refresh="1"' in filled.text
    assert 'data-refresh-interval="60"' in filled.text


def test_overview_uses_the_same_chart_partial(gui_client: TestClient, gui_root: Path) -> None:
    gui_client.get("/view/pro", follow_redirects=True)
    _db(gui_root).close()
    response = gui_client.get("/")
    assert response.status_code == 200
    html = response.text
    assert t("equity_chart", "en") in html
    assert t("perf_chart_empty", "en") in html
    assert 'id="pnl-chart"' not in html
    # Overview parent already refreshes every 5 s; independent chart polling
    # would duplicate network requests and timers on every parent swap.
    assert 'hx-get="/partials/status"' in html
    assert 'data-refresh-interval="5"' in html
    assert 'hx-get="/partials/session-pnl"' not in html
    assert html.count('id="session-pnl-chart"') == 1


def test_performance_and_partial_unauth_redirect_to_login(gui_root: Path) -> None:
    from signalpilot.gui.auth import set_password

    set_password(gui_root / "data", "testpass123456")
    app = create_app(
        host="127.0.0.1",
        root=gui_root,
        config_path=gui_root / "configs" / "local.yaml",
        env_path=gui_root / ".env",
        data_dir=gui_root / "data",
        default_lang="en",
    )
    client = TestClient(app)
    for path in ("/system/performance", "/partials/session-pnl"):
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 303, path
        assert "/login" in response.headers.get("location", "")
        assert response.status_code != 500


def test_fa_performance_strings_are_translated() -> None:
    keys = (
        "intro_performance",
        "perf_hero_empty_title",
        "perf_hero_empty_body",
        "perf_chart_help",
        "perf_chart_empty",
        "perf_meaning_title",
        "perf_meaning_session",
        "perf_context_paper",
        "perf_week_pnl",
    )
    for key in keys:
        assert t(key, "fa")
        assert t(key, "fa") != t(key, "en"), key
        assert t(key, "fa").isascii() is False or "USDT" in t(key, "fa")
