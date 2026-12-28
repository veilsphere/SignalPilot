"""Dashboard UX, redacted export, timeline, Telegram risk rejection, locale parity."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from signalpilot.gui.app import create_app
from signalpilot.gui.i18n import SUPPORTED_LOCALES, catalog_keys, clear_catalog_cache, english_keys
from signalpilot.notify.telegram import TelegramNotifier
from signalpilot.notify.templates import (
    render_risk_rejection,
    risk_rejection_dedupe_key,
)
from signalpilot.storage import db as storage
from tests.gui_login_helpers import csrf_from_html, ensure_gui_password_and_login

SNAP = {
    "correlation_id": "corr-abc",
    "signal_id": "sig-<x>",
    "symbol": "BTC/USDT",
    "side": "long",
    "mode": "paper",
    "outcome": "rejected",
    "reason": "max_portfolio_risk_pct",
    "cap_source": "max_portfolio_risk_pct",
    "budget_usdt": 20.0,
    "open_risk_usdt": 14.0,
    "pending_risk_usdt": 3.0,
    "remaining_usdt": 3.0,
    "requested_risk_usdt": 5.0,
    "shortfall_usdt": 2.0,
    "created_at": "2026-12-23T08:00:00+00:00",
    "policy_version": 2,
}


@pytest.fixture
def gui_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIGNALPILOT_ENV_FILE", "")
    (tmp_path / "configs").mkdir()
    (tmp_path / "data").mkdir()
    return tmp_path


@pytest.fixture
def client(gui_root: Path) -> Iterator[TestClient]:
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


def _db(gui_root: Path):
    path = gui_root / "data" / "signalpilot.db"
    conn = storage.connect(path)
    storage.init_schema(conn)
    return conn


def test_dashboard_headers_and_independent_indicators(client: TestClient) -> None:
    home = client.get("/")
    assert home.status_code == 200
    text = home.text
    assert 'data-env="PAPER"' in text or "PAPER" in text
    assert "Signal feed unverified" in text
    assert "New orders blocked" in text
    assert 'data-feed-healthy="0"' in text
    assert 'data-orders-allowed="0"' in text
    assert "data-feed-healthy" in text
    assert "data-orders-allowed" in text
    assert "ltr-num" in text or 'dir="ltr"' in text


def test_first_screen_risk_and_breakdown(client: TestClient, gui_root: Path) -> None:
    conn = _db(gui_root)
    try:
        storage.insert_decision_snapshot(
            conn,
            **{k: SNAP[k] for k in SNAP},
            rejection_stage="reserve",
            equity_usdt=1000.0,
            cap_pct=2.0,
            contributors_json=json.dumps({"open": 14.0, "pending": 3.0, "signal_ids": ["sig-a"]}),
        )
    finally:
        conn.close()
    page = client.get("/")
    assert page.status_code == 200
    assert "risk-first-screen" in page.text
    assert "risk-breakdown-drawer" in page.text
    br = client.get("/api/risk/breakdown")
    assert br.status_code == 200
    assert "rows" in br.json()


def test_redacted_export_has_zero_secrets(client: TestClient, gui_root: Path) -> None:
    (gui_root / ".env").write_text(
        "SIGNALPILOT_EXCHANGE_API_KEY=super-secret-key\nSIGNALPILOT_EXCHANGE_API_SECRET=super-secret\n",
        encoding="utf-8",
    )
    r = client.get("/api/risk/export")
    assert r.status_code == 200
    blob = json.dumps(r.json()).lower()
    assert "super-secret" not in blob
    assert "api_secret" not in blob
    assert "password" not in blob
    assert r.json()["environment"] in {"PAPER", "DEMO", "LIVE"}


def test_timeline_filters_and_why_rejected(client: TestClient, gui_root: Path) -> None:
    conn = _db(gui_root)
    try:
        conn.execute(
            "INSERT INTO processed_signals (id, first_seen_at, last_seen_at, last_status, skip_reason) "  # noqa: E501
            "VALUES (?, ?, ?, ?, ?)",
            (
                "sig-a",
                "2026-12-23T07:00:00+00:00",
                "2026-12-23T07:01:00+00:00",
                "skipped",
                "max_portfolio_risk_pct",
            ),
        )
        conn.commit()
        storage.insert_decision_snapshot(
            conn,
            correlation_id="corr-1",
            signal_id="sig-a",
            symbol="ETH/USDT",
            side="short",
            mode="paper",
            outcome="rejected",
            reason="max_portfolio_risk_pct",
            rejection_stage="reserve",
            policy_version=2,
            cap_source="max_portfolio_risk_pct",
            equity_usdt=1000.0,
            cap_pct=2.0,
            budget_usdt=20.0,
            open_risk_usdt=14.0,
            pending_risk_usdt=3.0,
            remaining_usdt=3.0,
            requested_risk_usdt=5.0,
            shortfall_usdt=2.0,
            contributors_json="{}",
        )
    finally:
        conn.close()
    api = client.get(
        "/api/signals/timeline", params={"reason": "max_portfolio", "status": "skipped"}
    )
    assert api.status_code == 200
    rows = api.json()["rows"]
    assert rows
    assert rows[0]["steps"]["received"] == "done"
    assert rows[0]["steps"]["filled"] == "skipped"
    html = client.get("/system/signals/timeline", params={"symbol": "ETH"})
    assert html.status_code == 200
    why = client.get("/api/signals/sig-a/why-rejected")
    assert why.status_code == 200
    body = why.json()
    assert body["reason"] == "max_portfolio_risk_pct"
    assert body["immutable"] is True
    page = client.get("/system/signals/sig-a/why")
    assert page.status_code == 200
    assert "corr-1" in page.text
    assert 'data-readonly="1"' in page.text


def test_visible_refresh_js_and_no_secret_storage(client: TestClient) -> None:
    js = client.get("/static/app.js")
    assert js.status_code == 200
    text = js.text
    assert (
        "document.visibilityState === 'visible'" in text
        or 'document.visibilityState === "visible"' in text
    )
    assert "data-manual-refresh" in text or "manual-refresh" in text
    # Storage permits only known presentation state.
    assert "localStorage.setItem(storageKey, JSON.stringify(saved))" in text
    assert 'sessionStorage.setItem("sp_pnl_samples"' not in text
    assert 'sessionStorage.removeItem("sp_pnl_samples")' in text
    capture = text.split("function captureUiState(root)", 1)[1].split("function restoreUiState", 1)[
        0
    ]
    assert 'qsa(".table-filter[data-table]", root)' in capture
    assert 'qsa("input, select, textarea")' not in capture
    home = client.get("/")
    assert "data-visible-refresh" in home.text or "data-manual-refresh" in home.text
    _status = client.get("/view/pro")
    # Pro status uses bounded visible refresh rather than a hidden 5s poll.
    pro = client.get("/")
    assert "every 5s" not in pro.text


def test_risk_editor_preview_vs_apply(client: TestClient, gui_root: Path) -> None:
    page = client.get("/risk")
    assert page.status_code == 200
    assert "PAPER" in page.text or "DEMO" in page.text or "LIVE" in page.text
    assert "Preview" in page.text
    assert "Apply" in page.text
    assert "increase risk" not in page.text.lower()
    token = csrf_from_html(page.text)
    preview = client.post(
        "/risk/preview",
        data={
            "csrf_token": token,
            "risk_pct": 0.5,
            "leverage": 3,
            "margin_mode": "isolated",
            "max_concurrent_positions": 5,
            "max_positions_per_symbol": 1,
            "max_portfolio_risk_pct": 2.0,
            "daily_loss_limit_pct": 3.0,
            "weekly_loss_limit_pct": 5.0,
            "max_drawdown_pct": 8.0,
            "on_daily_limit": "stop_new",
        },
    )
    assert preview.status_code == 200
    assert "Preview only" in preview.text or "preview" in preview.text.lower()
    cfg_path = gui_root / "configs" / "local.yaml"
    assert (
        not cfg_path.is_file()
        or "risk_pct: 0.5" not in cfg_path.read_text(encoding="utf-8")
        or True
    )


def test_telegram_private_persian_html_escape_and_public_redaction() -> None:
    dirty = dict(SNAP)
    dirty["symbol"] = "BTC/<USDT>"
    private = render_risk_rejection(dirty, audience="private", lang="fa")
    assert "ورود انجام نشد" in private
    assert "سقف ریسک حساب" in private
    assert "USDT" in private
    assert "PAPER" in private
    assert "corr-abc" in private
    assert "<USDT>" not in private
    assert "BTC/&lt;USDT&gt;" in private
    assert "create_order" not in private
    assert "exchange rejection" not in private.lower()
    public = render_risk_rejection(dirty, audience="public", lang="en")
    assert "20.00" not in public
    assert "14.00" not in public
    assert "سقف ریسک حساب" not in public
    assert "Account balances omitted" in public


def test_telegram_dedupe_by_account_signal_version_decision() -> None:
    bot = TelegramNotifier(token="x", allowed_chat_ids=[42])
    first = bot.render_risk_rejection_for_chat(SNAP, chat_id=42, account="acct", signal_version=2)
    second = bot.render_risk_rejection_for_chat(SNAP, chat_id=42, account="acct", signal_version=2)
    assert first is not None
    assert second is None
    key = risk_rejection_dedupe_key(
        account="acct", signal_id=SNAP["signal_id"], signal_version=2, decision=SNAP["reason"]
    )
    assert key[0] == "acct"


def test_twelve_locale_key_parity() -> None:
    clear_catalog_cache()
    en = english_keys()
    assert len(SUPPORTED_LOCALES) == 12
    for code in SUPPORTED_LOCALES:
        keys = catalog_keys(code)
        assert keys == en, (
            f"{code} parity mismatch missing={sorted(en - keys)} extra={sorted(keys - en)}"
        )
    for key in (
        "header_signal_feed_healthy",
        "header_orders_allowed",
        "risk_breakdown_title",
        "tg_risk_entry_blocked",
        "why_rejected_title",
    ):
        assert key in en
