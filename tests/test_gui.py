"""GUI dashboard routes: secrets masking, CSRF, auth, start/stop, read-only probe."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from signalpilot.envfile import mask_secret, read_env_map, upsert_env_keys
from signalpilot.gui.app import create_app
from signalpilot.gui.auth import LIVE_CONFIRM_PHRASE, auth_store_path, set_password
from tests.gui_login_helpers import ensure_gui_password_and_login, first_run_set_password
from signalpilot.gui.botctl import BotController
from signalpilot.gui.connection import probe_connections
from signalpilot.secrets import Secrets


@pytest.fixture
def gui_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIGNALPILOT_ENV_FILE", "")
    (tmp_path / "configs").mkdir()
    (tmp_path / "data").mkdir()
    return tmp_path


@pytest.fixture
def client_loopback(gui_root: Path) -> Iterator[TestClient]:
    app = create_app(
        host="127.0.0.1",
        root=gui_root,
        config_path=gui_root / "configs" / "local.yaml",
        env_path=gui_root / ".env",
        data_dir=gui_root / "data",
        default_lang="en",
    )
    with TestClient(app) as client:
        ensure_gui_password_and_login(client, gui_root / "data")
        yield client


@pytest.fixture
def client_public(gui_root: Path) -> Iterator[TestClient]:
    app = create_app(
        host="0.0.0.0",
        root=gui_root,
        config_path=gui_root / "configs" / "local.yaml",
        env_path=gui_root / ".env",
        data_dir=gui_root / "data",
        default_lang="en",
    )
    with TestClient(app) as client:
        yield client


def _csrf(html: str) -> str:
    marker = 'name="csrf_token" value="'
    assert marker in html
    start = html.index(marker) + len(marker)
    end = html.index('"', start)
    return html[start:end]


def test_mask_secret_never_returns_full_value() -> None:
    secret = "mtb_live_SUPERSECRETVALUE123"
    masked = mask_secret(secret)
    assert secret not in masked
    assert masked.startswith("mtb_")


def test_upsert_env_keeps_blank_and_chmods(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    upsert_env_keys({"SIGNALPILOT_MTB_API_KEY": "mtb_live_aaa"}, path)
    upsert_env_keys({"SIGNALPILOT_MTB_API_KEY": ""}, path)  # keep previous
    values = read_env_map(path)
    assert values["SIGNALPILOT_MTB_API_KEY"] == "mtb_live_aaa"
    if os.name != "nt":
        assert (path.stat().st_mode & 0o777) == 0o600


def test_status_page_loads_on_loopback(client_loopback: TestClient, gui_root: Path) -> None:
    r = client_loopback.get("/", follow_redirects=False)
    assert r.status_code == 200
    assert "SignalPilot" in r.text or "سیگنال" in r.text
    assert "mtb_live_" not in r.text


def test_setup_saves_secrets_masked(client_loopback: TestClient, gui_root: Path) -> None:
    page = client_loopback.get("/setup")
    assert page.status_code == 200
    token = _csrf(page.text)
    secret = "mtb_live_NEVER_RENDER_ME_XYZ"
    r = client_loopback.post(
        "/setup",
        data={
            "csrf_token": token,
            "exchange": "lbank",
            "market_type": "spot",
            "mtb_key": secret,
            "exchange_key": "exkey123456",
            "exchange_secret": "exsecret999",
            "passphrase": "",
            "uid": "",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    env = (gui_root / ".env").read_text(encoding="utf-8")
    assert secret in env  # stored
    page2 = client_loopback.get("/setup")
    assert secret not in page2.text
    assert "exsecret999" not in page2.text
    assert "mtb_" in page2.text  # masked prefix ok


def test_csrf_rejected(client_loopback: TestClient) -> None:
    r = client_loopback.post(
        "/setup",
        data={
            "csrf_token": "bogus",
            "exchange": "binance",
            "market_type": "spot",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "error=csrf" in r.headers["location"]


def test_loopback_protected_without_password(client_public: TestClient) -> None:
    r = client_public.get("/", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"].startswith("/login")


def test_auth_required_when_not_localhost(client_public: TestClient, gui_root: Path) -> None:
    r = client_public.get("/", follow_redirects=False)
    assert r.status_code == 303
    assert "/login" in r.headers["location"]

    login = client_public.get("/login")
    first_run_set_password(client_public, "correct-horse")
    assert auth_store_path(gui_root / "data").is_file()
    home = client_public.get("/")
    assert home.status_code == 200


def test_wrong_password_rejected(client_public: TestClient, gui_root: Path) -> None:
    set_password(gui_root / "data", "correct-horse")
    login = client_public.get("/login")
    token = _csrf(login.text)
    r = client_public.post(
        "/login",
        data={"csrf_token": token, "username": "admin", "password": "wrong-password"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "error=wrong" in r.headers["location"]


def test_live_mode_requires_typed_confirmation(client_loopback: TestClient) -> None:
    page = client_loopback.get("/mode")
    token = _csrf(page.text)
    r = client_loopback.post(
        "/mode",
        data={
            "csrf_token": token,
            "mode": "live",
            "no_withdrawal": "1",
            "live_confirm": "nope",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "error=live" in r.headers["location"]

    page = client_loopback.get("/mode")
    token = _csrf(page.text)
    r2 = client_loopback.post(
        "/mode",
        data={
            "csrf_token": token,
            "mode": "live",
            "no_withdrawal": "1",
            "live_confirm": LIVE_CONFIRM_PHRASE,
        },
        follow_redirects=False,
    )
    assert r2.status_code == 303
    assert "flash=saved" in r2.headers["location"]


def test_start_stop_via_bot_controller(gui_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctl = BotController(gui_root / "data")
    pops: list[list[str]] = []

    class FakeProc:
        pid = 4242

    def fake_popen(cmd: list[str], **kwargs: Any) -> FakeProc:
        pops.append(cmd)
        return FakeProc()

    monkeypatch.setattr("signalpilot.gui.botctl.subprocess.Popen", fake_popen)
    monkeypatch.setattr(BotController, "_pid_alive", staticmethod(lambda pid: True))

    cfg = gui_root / "configs" / "local.yaml"
    cfg.write_text("mode: paper\n", encoding="utf-8")
    from signalpilot.config import Mode

    st = ctl.start(cfg, mode=Mode.paper, cwd=gui_root)
    assert st.running
    assert st.pid == 4242
    assert pops and "start" in pops[0]

    killed: list[int] = []

    def fake_kill(pid: int, sig: int) -> None:
        killed.append(pid)
        raise ProcessLookupError

    monkeypatch.setattr("signalpilot.gui.botctl.os.kill", fake_kill)
    monkeypatch.setattr(BotController, "_pid_alive", staticmethod(lambda pid: False))
    st2 = ctl.stop()
    assert not st2.running
    assert killed == [4242]


def test_start_stop_routes(client_loopback: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    class FakeCtl:
        def __init__(self, data_dir: Path) -> None:
            self.data_dir = data_dir

        def start(self, *a: Any, **k: Any) -> Any:
            calls.append("start")
            return MagicMock(running=True, pid=1)

        def stop(self, *a: Any, **k: Any) -> Any:
            calls.append("stop")
            return MagicMock(running=False, pid=None)

        def status(self) -> Any:
            return MagicMock(running=False, pid=None)

        def read_log_tail(self, **k: Any) -> str:
            return ""

    monkeypatch.setattr("signalpilot.gui.routes.BotController", FakeCtl)
    client_loopback.get("/view/pro", follow_redirects=False)
    page = client_loopback.get("/")
    token = _csrf(page.text)
    r = client_loopback.post(
        "/control/start", data={"csrf_token": token}, follow_redirects=False
    )
    assert r.status_code == 303 and "started" in r.headers["location"]
    page = client_loopback.get("/")
    token = _csrf(page.text)
    r2 = client_loopback.post(
        "/control/stop", data={"csrf_token": token}, follow_redirects=False
    )
    assert r2.status_code == 303 and "flash=stopped" in r2.headers["location"]
    assert "error=stop_failed" not in r2.headers["location"]
    assert calls == ["start", "stop"]


def test_control_stop_is_honest_when_unit_stays_up(
    client_loopback: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FakeCtl:
        def __init__(self, data_dir: Path) -> None:
            self.data_dir = data_dir

        def stop(self, *a: Any, **k: Any) -> Any:
            return MagicMock(running=True, pid=99)

        def status(self) -> Any:
            return MagicMock(running=True, pid=99)

        def read_log_tail(self, **k: Any) -> str:
            return ""

    monkeypatch.setattr("signalpilot.gui.routes.BotController", FakeCtl)
    client_loopback.get("/view/pro", follow_redirects=False)
    page = client_loopback.get("/")
    token = _csrf(page.text)
    r = client_loopback.post(
        "/control/stop", data={"csrf_token": token}, follow_redirects=False
    )
    assert r.status_code == 303
    assert "error=stop_failed" in r.headers["location"]
    assert "flash=stopped" not in r.headers["location"]


def test_test_connection_is_read_only_with_mocked_adapters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from signalpilot.config import default_config

    cfg = default_config()
    secrets = Secrets(
        mtb_api_key="mtb_live_x",
        exchange_api_key="k",
        exchange_api_secret="s",
    )

    class FakeClient:
        def get_me(self) -> dict[str, str]:
            return {"plan": "pro"}

        def close(self) -> None:
            return None

    class FakeAdapter:
        def connect(self) -> None:
            return None

        def load_markets(self) -> dict[str, int]:
            return {"BTC/USDT": 1}

        def fetch_balance_quote(self, quote: str = "USDT") -> float:
            return 12.5

        def close(self) -> None:
            return None

        def create_order(self, *a: Any, **k: Any) -> None:
            raise AssertionError("create_order must not be called")

    monkeypatch.setattr("signalpilot.gui.connection.MtbClient", lambda **k: FakeClient())
    monkeypatch.setattr(
        "signalpilot.gui.connection.create_adapter", lambda cfg, secrets: FakeAdapter()
    )
    probe = probe_connections(cfg, secrets)
    assert probe.ok
    names = {c["name"] for c in probe.checks}
    assert "mtb" in names and "exchange" in names
    assert all("mtb_live_x" not in c["detail"] for c in probe.checks)


def test_test_connection_route_uses_probe(
    client_loopback: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from signalpilot.gui.connection import ProbeResult

    fake = ProbeResult(ok=True)
    fake.add("mtb", True, "ok")
    fake.add("exchange", True, "markets=1 (read-only; no orders)")

    with patch("signalpilot.gui.routes.probe_connections", return_value=fake):
        page = client_loopback.get("/")
        token = _csrf(page.text)
        r = client_loopback.post("/test-connection", data={"csrf_token": token})
        assert r.status_code == 200
        assert "read-only" in r.text
        assert "mtb_live" not in r.text


def test_healthz_public(client_public: TestClient) -> None:
    r = client_public.get("/healthz")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_logs_page(client_loopback: TestClient, gui_root: Path) -> None:
    log = gui_root / "data" / "bot.log"
    log.write_text("hello secret=SHOULD_STAY\n", encoding="utf-8")
    r = client_loopback.get("/logs")
    assert r.status_code == 200
    assert "hello" in r.text
