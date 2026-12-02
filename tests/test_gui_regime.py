"""Market regime page and ingest of real optional feed fields."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from signalpilot.gui.account_feed import format_feed_timestamp
from signalpilot.gui.app import create_app
from signalpilot.gui.i18n import t
from signalpilot.gui.regime_view import build_regime_view, format_confidence
from signalpilot.regime.mtb_feed import poll_mtb_regime
from signalpilot.signals.client import MtbClient
from signalpilot.storage import db as storage
from signalpilot.storage.db import PersistedRegime
from tests.gui_login_helpers import ensure_gui_password_and_login


class _MockTransport(httpx.MockTransport):
    def __init__(self, routes: dict[str, httpx.Response]) -> None:
        self._routes = routes
        super().__init__(self._dispatch)

    def _dispatch(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        for key, resp in self._routes.items():
            if path == key or path.endswith(key):
                return resp
        return httpx.Response(404, json={"detail": "not found"})


@pytest.fixture
def gui_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIGNALPILOT_ENV_FILE", "")
    (tmp_path / "configs").mkdir()
    (tmp_path / "data").mkdir()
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
    return client


def _db(tmp_path: Path):
    conn = storage.connect(tmp_path / "data" / "signalpilot.db")
    storage.init_schema(conn)
    return conn


def test_format_confidence_does_not_invent_values() -> None:
    assert format_confidence(None) is None
    assert format_confidence(0.5) == "50%"
    assert format_confidence(0.55) == "55%"


def test_regime_view_hides_null_rows_and_seed_received_at() -> None:
    seed = PersistedRegime(state="UNKNOWN", received_at="2026-12-01T12:00:00+00:00")
    view = build_regime_view(seed)
    assert view.feed_missing
    assert view.effective_state == "UNKNOWN"
    assert view.metadata == ()
    assert view.received_iso is None

    live = PersistedRegime(
        state="CAUTION",
        source="mtb_api.mkt.v2",
        revision=1,
        confidence=0.5,
        expires_at="2026-12-02T00:00:00+00:00",
        received_at="2026-12-01T12:19:21.076180+00:00",
        label_v1="strong_down",
        macro_state="trend_down",
        breadth_state="mixed",
        highvol_dir=None,
        candle_close_time="2026-12-01T00:00:00+00:00",
        as_of="2026-12-01T00:00:00+00:00",
    )
    view = build_regime_view(live, now=datetime(2026, 12, 1, 13, 0, tzinfo=UTC))
    keys = [row.key for row in view.metadata]
    assert "highvol_dir" not in keys
    assert "label_v1" in keys
    assert "source" in keys
    assert view.effective_state == "CAUTION"
    assert not view.expired
    assert view.confidence_display == "50%"


def test_regime_view_expired_becomes_unknown() -> None:
    live = PersistedRegime(
        state="CAUTION",
        source="mtb_api.mkt.v2",
        expires_at="2026-12-01T00:00:00+00:00",
        received_at="2026-11-30T12:00:00+00:00",
    )
    view = build_regime_view(live, now=datetime(2026, 12, 1, 12, 0, tzinfo=UTC))
    assert view.expired
    assert view.effective_state == "UNKNOWN"
    assert view.stored_state == "CAUTION"
    assert any(row.key == "stored_state" for row in view.metadata)


def test_regime_page_renders_stored_regime(gui_client: TestClient, tmp_path: Path) -> None:
    gui_client.get("/view/pro", follow_redirects=True)
    conn = _db(tmp_path)
    expires_at = (datetime.now(UTC) + timedelta(days=1)).replace(microsecond=0).isoformat()
    storage.save_market_regime(
        conn,
        PersistedRegime(
            state="CAUTION",
            source="mtb_api.mkt.v2",
            revision=1,
            confidence=0.5,
            expires_at=expires_at,
            received_at="2026-12-01T12:19:21.076180+00:00",
            label_v1="strong_down",
            macro_state="trend_down",
            breadth_state="mixed",
            candle_close_time="2026-12-01T00:00:00+00:00",
            as_of="2026-12-01T00:00:00+00:00",
        ),
    )
    conn.close()
    response = gui_client.get("/system/regime")
    assert response.status_code == 200
    html = response.text
    assert t("regime_meaning_caution", "en") in html
    assert t("regime_not_a_trade", "en") in html
    assert t("regime_legend_title", "en") in html
    assert t("regime_state_crisis", "en") in html
    assert "CAUTION" in html
    assert "mtb_api.mkt.v2" in html
    assert "strong_down" in html
    assert "trend_down" in html
    assert "mixed" in html
    assert "50%" in html
    assert format_feed_timestamp(expires_at) in html
    assert t("regime_highvol_dir", "en") not in html
    assert t("intro_regime", "en") in html
    assert t("pro_help_regime", "en") in html


def test_regime_page_renders_unknown_without_feed(gui_client: TestClient, tmp_path: Path) -> None:
    gui_client.get("/view/pro", follow_redirects=True)
    _db(tmp_path).close()
    response = gui_client.get("/system/regime")
    assert response.status_code == 200
    html = response.text
    assert t("regime_unknown_label", "en") in html
    assert t("regime_feed_unavailable_body", "en") in html
    assert t("regime_not_a_trade", "en") in html
    assert t("regime_legend_title", "en") in html
    assert t("regime_expired_title", "en") not in html
    assert t("regime_details_title", "en") not in html


def test_regime_page_renders_expired_as_unknown(gui_client: TestClient, tmp_path: Path) -> None:
    gui_client.get("/view/pro", follow_redirects=True)
    conn = _db(tmp_path)
    storage.save_market_regime(
        conn,
        PersistedRegime(
            state="CAUTION",
            source="mtb_api.mkt.v2",
            expires_at="2026-11-30T00:00:00+00:00",
            received_at="2026-11-29T12:00:00+00:00",
        ),
    )
    conn.close()
    response = gui_client.get("/system/regime")
    assert response.status_code == 200
    html = response.text
    assert t("regime_expired_title", "en") in html
    assert t("regime_expired_help", "en") in html
    assert t("regime_state_unknown", "en") in html
    assert "CAUTION" in html
    assert "mtb_api.mkt.v2" in html


def test_mtb_regime_feed_persists_optional_fields(tmp_path: Path) -> None:
    transport = _MockTransport(
        {
            "/ext/market-regime": httpx.Response(
                200,
                json={
                    "data": {
                        "state": "CAUTION",
                        "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                        "revision": 1,
                        "confidence": 0.5,
                        "source": "mtb_api.mkt.v2",
                        "label_v1": "strong_down",
                        "macro_state": "trend_down",
                        "breadth_state": "mixed",
                        "highvol_dir": None,
                        "candle_close_time": "2026-12-01T00:00:00+00:00",
                        "as_of": "2026-12-01T00:00:00+00:00",
                    }
                },
            )
        }
    )
    client = MtbClient(transport=transport, api_key="k")
    conn = storage.connect(tmp_path / "reg.db")
    storage.init_schema(conn)
    assert poll_mtb_regime(conn, client)
    regime = storage.load_market_regime(conn)
    assert regime.state == "CAUTION"
    assert regime.source == "mtb_api.mkt.v2"
    assert regime.revision == 1
    assert regime.confidence == 0.5
    assert regime.label_v1 == "strong_down"
    assert regime.macro_state == "trend_down"
    assert regime.breadth_state == "mixed"
    assert regime.highvol_dir is None
    assert regime.candle_close_time == "2026-12-01T00:00:00+00:00"
    assert regime.as_of == "2026-12-01T00:00:00+00:00"
    client.close()
    conn.close()


def test_fa_regime_strings_are_translated() -> None:
    keys = (
        "intro_regime",
        "regime_unknown_label",
        "regime_not_a_trade",
        "regime_meaning_caution",
        "regime_expired_help",
        "regime_legend_title",
    )
    for key in keys:
        assert t(key, "fa")
        assert t(key, "fa") != t(key, "en"), key
