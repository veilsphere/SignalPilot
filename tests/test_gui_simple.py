"""Simple dashboard: presets, apply_preset, and /simple/start safety."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import yaml
from fastapi.testclient import TestClient

from signalpilot.config import Mode, default_config, load_config
from signalpilot.gui.configio import mark_setup_complete, save_app_config
from signalpilot.storage import db as storage
from signalpilot.envfile import upsert_env_keys
from signalpilot.gui.app import create_app
from signalpilot.gui.auth import LIVE_CONFIRM_PHRASE
from tests.gui_login_helpers import ensure_gui_password_and_login
from signalpilot.gui.i18n import clear_catalog_cache, t
from signalpilot.gui.presets import PRESETS_DIR, apply_preset, list_preset_ids
from signalpilot.secrets import (
    ENV_EXCHANGE_API_KEY,
    ENV_EXCHANGE_API_SECRET,
    ENV_MTB_API_KEY,
)


@pytest.fixture
def gui_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIGNALPILOT_ENV_FILE", "")
    (tmp_path / "configs").mkdir()
    (tmp_path / "data").mkdir()
    return tmp_path


@pytest.fixture
def client(gui_root: Path) -> TestClient:
    clear_catalog_cache()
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


def _csrf(html: str) -> str:
    marker = 'name="csrf_token" value="'
    start = html.index(marker) + len(marker)
    end = html.index('"', start)
    return html[start:end]


_SECRET_HINTS = ("api_key", "secret", "passphrase", "password", "token")


@pytest.mark.parametrize("preset_id", list_preset_ids())
def test_committed_presets_are_paper_only(preset_id: str) -> None:
    path = PRESETS_DIR / f"{preset_id}.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert raw["mode"] == "paper"
    assert raw.get("process_state") == "stopped"
    assert "live" not in str(raw.get("mode", "")).lower() or raw["mode"] == "paper"
    assert "testnet" not in yaml.safe_dump(raw).lower().split("mode:")[0]
    for key in raw:
        assert not any(h in key.lower() for h in _SECRET_HINTS)
    assert "exchange" not in raw


def test_apply_preset_forces_paper_and_preserves_exchange() -> None:
    cfg = load_config(
        overrides={"mode": "live", "exchange": {"name": "kucoin", "market_type": "usdt_swap"}}
    )
    assert cfg.mode == Mode.live
    out = apply_preset(cfg, "paper_practice", mode="paper")
    assert out.mode == Mode.paper
    assert out.exchange.name == "kucoin"
    assert out.exchange.market_type == "usdt_swap"
    assert out.ui.preset == "paper_practice"
    assert out.risk.max_concurrent_positions == 1
    assert out.sizing.risk_pct == 0.25


def test_simple_home_defaults_paper_run_mode(client: TestClient) -> None:
    page = client.get("/")
    assert page.status_code == 200
    assert t("btn_start_paper", "en") in page.text
    assert 'name="run_mode" value="paper"' in page.text
    chunk = page.text.split('id="run-mode-paper"')[0]
    assert "checked" in chunk[-120:]
    assert 'action="/control/start"' not in page.text
    assert 'name="preset_id" value="paper_practice"' in page.text
    # Default card is practice (safest), not the busiest alphabetically-first id.
    practice = page.text.split('name="preset_id" value="paper_practice"', 1)[1][:80]
    assert "checked" in practice
    live_btn = page.text.find(t("btn_start_live", "en"))
    live_extra = page.text.find('id="live-extra"')
    if live_extra >= 0 and live_btn >= 0:
        assert "hidden" in page.text[live_extra : live_extra + 120]


def test_simple_start_applies_preset_and_starts(
    client: TestClient, gui_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []

    class FakeCtl:
        def __init__(self, data_dir: Path) -> None:
            self.data_dir = data_dir

        def start(self, *a: Any, **k: Any) -> Any:
            calls.append(k.get("mode"))
            return MagicMock(running=True, pid=9)

        def status(self) -> Any:
            return MagicMock(running=False, pid=None)

    monkeypatch.setattr("signalpilot.gui.routes.BotController", FakeCtl)
    page = client.get("/")
    token = _csrf(page.text)
    r = client.post(
        "/simple/start",
        data={
            "csrf_token": token,
            "preset_id": "paper_cautious",
            "run_mode": "paper",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    cfg_path = gui_root / "configs" / "local.yaml"
    assert cfg_path.is_file()
    saved = load_config(cfg_path)
    assert saved.risk.max_concurrent_positions == 2
    assert saved.sizing.risk_pct == 0.5
    assert saved.ui.preset == "paper_cautious"
    assert calls == [Mode.paper]


def test_live_start_rejected_without_confirm(
    client: TestClient, gui_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    class FakeCtl:
        def __init__(self, data_dir: Path) -> None:
            pass

        def start(self, *a: Any, **k: Any) -> Any:
            calls.append("start")
            return MagicMock(running=True)

        def status(self) -> Any:
            return MagicMock(running=False)

    monkeypatch.setattr("signalpilot.gui.routes.BotController", FakeCtl)
    page = client.get("/")
    token = _csrf(page.text)
    r = client.post(
        "/simple/start",
        data={
            "csrf_token": token,
            "preset_id": "paper_balanced",
            "run_mode": "live",
            "no_withdrawal": "1",
            "live_confirm": "nope",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "error=live" in r.headers["location"]
    assert not calls
    cfg_path = gui_root / "configs" / "local.yaml"
    if cfg_path.is_file():
        assert load_config(cfg_path).mode != Mode.live


def test_live_start_rejected_without_keys(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    class FakeCtl:
        def __init__(self, data_dir: Path) -> None:
            pass

        def start(self, *a: Any, **k: Any) -> Any:
            calls.append("start")
            return MagicMock(running=True)

        def status(self) -> Any:
            return MagicMock(running=False)

    monkeypatch.setattr("signalpilot.gui.routes.BotController", FakeCtl)
    page = client.get("/")
    token = _csrf(page.text)
    r = client.post(
        "/simple/start",
        data={
            "csrf_token": token,
            "preset_id": "paper_balanced",
            "run_mode": "live",
            "no_withdrawal": "1",
            "live_confirm": LIVE_CONFIRM_PHRASE,
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "error=keys_live" in r.headers["location"]
    assert not calls


def test_live_start_with_confirm_and_keys(
    client: TestClient, gui_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    upsert_env_keys(
        {
            ENV_MTB_API_KEY: "mtb_live_testkey12345",
            ENV_EXCHANGE_API_KEY: "exkey12345678",
            ENV_EXCHANGE_API_SECRET: "exsec12345678",
        },
        gui_root / ".env",
    )
    modes: list[Mode] = []

    class FakeCtl:
        def __init__(self, data_dir: Path) -> None:
            pass

        def start(self, *a: Any, **k: Any) -> Any:
            modes.append(k.get("mode"))
            return MagicMock(running=True)

        def status(self) -> Any:
            return MagicMock(running=False)

    monkeypatch.setattr("signalpilot.gui.routes.BotController", FakeCtl)
    page = client.get("/")
    token = _csrf(page.text)
    r = client.post(
        "/simple/start",
        data={
            "csrf_token": token,
            "preset_id": "paper_active",
            "run_mode": "live",
            "no_withdrawal": "1",
            "live_confirm": LIVE_CONFIRM_PHRASE,
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "flash=started" in r.headers["location"]
    cfg = load_config(gui_root / "configs" / "local.yaml")
    assert cfg.mode == Mode.live
    assert cfg.risk.max_concurrent_positions == 5
    assert modes == [Mode.live]


def test_live_start_kucoin_requires_passphrase(
    client: TestClient, gui_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = load_config(overrides={"exchange": {"name": "kucoin", "market_type": "spot"}})
    from signalpilot.gui.configio import save_app_config

    save_app_config(cfg, gui_root / "configs" / "local.yaml")
    upsert_env_keys(
        {
            ENV_MTB_API_KEY: "mtb_live_testkey12345",
            ENV_EXCHANGE_API_KEY: "exkey12345678",
            ENV_EXCHANGE_API_SECRET: "exsec12345678",
        },
        gui_root / ".env",
    )

    class FakeCtl:
        def __init__(self, data_dir: Path) -> None:
            pass

        def start(self, *a: Any, **k: Any) -> Any:
            return MagicMock(running=True)

        def status(self) -> Any:
            return MagicMock(running=False)

    monkeypatch.setattr("signalpilot.gui.routes.BotController", FakeCtl)
    page = client.get("/")
    token = _csrf(page.text)
    r = client.post(
        "/simple/start",
        data={
            "csrf_token": token,
            "preset_id": "paper_practice",
            "run_mode": "live",
            "no_withdrawal": "1",
            "live_confirm": LIVE_CONFIRM_PHRASE,
        },
        follow_redirects=False,
    )
    assert "error=keys_live" in r.headers["location"]


def test_simple_paper_balance_not_default_without_session(client: TestClient) -> None:
    page = client.get("/")
    assert page.status_code == 200
    assert "10000.00" not in page.text
    assert "10,000.00" not in page.text


def test_simple_i18n_keys_exist() -> None:
    for key in (
        "nav_simple",
        "nav_pro",
        "btn_start_paper",
        "preset_paper_practice_title",
        "error_preset_missing",
    ):
        assert t(key, "en")
        assert t(key, "fa")

def test_setup_complete_home_hides_preset_form(client: TestClient, gui_root: Path) -> None:
    cfg_path = gui_root / "configs" / "local.yaml"
    cfg = mark_setup_complete(default_config())
    save_app_config(cfg, cfg_path)
    page = client.get("/")
    assert page.status_code == 200
    assert t("account_mtb_signals_title", "en") in page.text
    assert 'id="simple-start-form"' not in page.text
    assert t("btn_change_config", "en") in page.text


def test_setup_complete_skipped_symbol_without_queue(
    client: TestClient, gui_root: Path
) -> None:
    cfg_path = gui_root / "configs" / "local.yaml"
    cfg = mark_setup_complete(default_config())
    save_app_config(cfg, cfg_path)
    db_path = gui_root / "data" / "signalpilot.db"
    conn = storage.connect(db_path)
    storage.init_schema(conn)
    storage.upsert_processed(
        conn,
        signal_id="sig-solo",
        status="open",
        raw_hash="solo",
        skip_reason="paper_or_inactive",
        symbol="DOGE/USDT",
        side="long",
    )
    conn.close()
    page = client.get("/")
    assert "DOGE/USDT" in page.text
    assert t("skip_reason_paper_or_inactive", "en") in page.text


def test_setup_complete_shows_skip_reason_in_feed(client: TestClient, gui_root: Path) -> None:
    cfg_path = gui_root / "configs" / "local.yaml"
    cfg = mark_setup_complete(default_config())
    save_app_config(cfg, cfg_path)
    db_path = gui_root / "data" / "signalpilot.db"
    conn = storage.connect(db_path)
    storage.init_schema(conn)
    storage.upsert_processed(
        conn,
        signal_id="sig-pepe",
        status="open",
        raw_hash="abc",
        skip_reason="paper_or_inactive",
    )
  # payload for symbol enrichment
    payload = (
        '{"id":"sig-pepe","symbol":"PEPE/USDT","side":"long","status":"open","raw":{"id":"sig-pepe"}}'
    )
    storage.enqueue_signal(
        conn,
        signal_id="sig-pepe",
        idempotency_key="sig-pepe:abc",
        payload_json=payload,
    )
    conn.close()
    page = client.get("/")
    assert "PEPE/USDT" in page.text
    assert t("skip_reason_paper_or_inactive", "en") in page.text


def test_signal_card_human_timestamp(client: TestClient, gui_root: Path) -> None:
    cfg_path = gui_root / "configs" / "local.yaml"
    cfg = mark_setup_complete(default_config())
    save_app_config(cfg, cfg_path)
    db_path = gui_root / "data" / "signalpilot.db"
    conn = storage.connect(db_path)
    storage.init_schema(conn)
    iso = "2026-12-01T09:58:22.352130+00:00"
    storage.upsert_processed(
        conn,
        signal_id="sig-time",
        status="open",
        raw_hash="t1",
        skip_reason="too_old",
        symbol="BTC/USDT",
        side="long",
        now_iso=iso,
    )
    conn.close()
    page = client.get("/")
    assert page.status_code == 200
    import re

    visible = re.sub(r'datetime="[^"]*"', "", page.text)
    assert re.search(r">\s*\d{4}-\d{2}-\d{2}T\d", visible) is None
    assert 'datetime="2026-12-01T09:58:22.352130+00:00"' in page.text
    assert "10:58" in page.text or "2026-12-01 10:58" in page.text


def test_skip_reason_too_old_mentions_five_minutes() -> None:
    en = t("skip_reason_too_old", "en")
    fa = t("skip_reason_too_old", "fa")
    assert "5" in en and "minute" in en.lower()
    assert "۵" in fa or "5" in fa
    assert "دقیقه" in fa


def test_simple_header_pro_support_not_sidebar_cards(client: TestClient) -> None:
    page = client.get("/")
    html = page.text
    assert "sp-header-pro" in html
    assert 'href="/view/pro"' in html
    assert 'href="/logs"' in html and t("help_support_btn", "en") in html
    assert "sp-side-pro" not in html
    assert "sp-side-help" not in html


def test_collapsible_nav_on_simple_and_pro(client: TestClient) -> None:
    r = client.get("/")
    assert "sp-nav-group-btn" in r.text
    assert 'data-nav-mode="simple"' in r.text
    client.get("/view/pro", follow_redirects=True)
    r2 = client.get("/")
    assert 'data-nav-mode="pro"' in r2.text
    assert "sp-nav-group-btn" in r2.text


def test_simple_start_sets_setup_complete_flag(
    client: TestClient, gui_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FakeCtl:
        def __init__(self, data_dir: Path) -> None:
            pass

        def start(self, *a: Any, **k: Any) -> Any:
            return MagicMock(running=True, pid=1)

        def status(self) -> Any:
            return MagicMock(running=False, pid=None)

    monkeypatch.setattr("signalpilot.gui.routes.BotController", FakeCtl)
    page = client.get("/")
    token = _csrf(page.text)
    r = client.post(
        "/simple/start",
        data={"csrf_token": token, "preset_id": "paper_practice", "run_mode": "paper"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    saved = load_config(gui_root / "configs" / "local.yaml")
    assert saved.ui.setup_complete is True


def test_simple_wizard_markup_and_preset_cards(client: TestClient) -> None:
    page = client.get("/")
    assert page.status_code == 200
    html = page.text
    assert 'data-wizard' in html
    assert 'class="wizard-pane active" data-step="1"' in html or 'wizard-pane active' in html
    assert 'data-step="2"' in html and 'data-step="3"' in html
    assert "data-wizard-back" in html
    assert "data-wizard-next" in html
    assert "paper-mode-toggle" not in html
    practice = html.split('name="preset_id" value="paper_practice"', 1)[1][:120]
    assert "checked" in practice
    assert 'value="paper_cautious"' in html


def test_balance_empty_state_no_success_toggle(client: TestClient) -> None:
    page = client.get("/")
    assert page.status_code == 200
    assert t("balance_session_empty", "en") in page.text
    assert "paper-mode-toggle" not in page.text


def test_setup_route_simple_wizard_when_complete(
    client: TestClient, gui_root: Path
) -> None:
    cfg = mark_setup_complete(default_config())
    save_app_config(cfg, gui_root / "configs" / "local.yaml")
    page = client.get("/setup")
    assert page.status_code == 200
    assert 'id="simple-start-form"' in page.text
    assert 'data-wizard' in page.text
    assert t("simple_wizard_title", "en") in page.text
    home = client.get("/")
    assert 'id="simple-start-form"' not in home.text


def test_paper_balance_ignores_zero_pnl_history() -> None:
    from signalpilot.config import default_config
    from signalpilot.gui.overview_data import balance_summary

    cfg = default_config()
    out = balance_summary(cfg, None, session_pnl=0.0, equity_high_water=None, has_history=True)
    assert out["unavailable"] is True
    assert out["amount"] is None
    observed = balance_summary(
        cfg, None, session_pnl=0.0, equity_high_water=10250.0, has_history=True
    )
    assert observed["unavailable"] is False
    assert observed["amount"] == 10250.0
