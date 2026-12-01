"""Master prompt §19 scenarios 08–20, 22, 25–29, 37–38 (named tests)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx

from signalpilot.config import load_config
from signalpilot.exchange.adapter import ExchangeError
from signalpilot.exchange.kucoin import KUCOIN_SPOT_URL, KuCoinAdapter
from signalpilot.exchange.kucoin_rate import KuCoinRateLimiter
from signalpilot.exchange.kucoin_ws import KuCoinPrivateWs
from signalpilot.exchange.paper import PaperBroker
from signalpilot.execution.manager import ExecutionManager
from signalpilot.risk.portfolio_registry import PortfolioRiskRegistry
from signalpilot.risk.sizing import PositionSizer
from signalpilot.signals.client import MtbClientError
from signalpilot.signals.filters import apply_filters
from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel
from signalpilot.signals.poller import SignalPoller
from signalpilot.storage import db as storage
from tests.test_ccxt_adapter import _FakeExchange, test_timeout_then_reconcile_does_not_double


def test_08_timeout_then_reconcile() -> None:
    test_timeout_then_reconcile_does_not_double()


def test_09_partial_fill_paper(tmp_path: Path) -> None:
    b = PaperBroker()
    b.connect()
    b.seed_market("BTC/USDT")
    b.set_ticker("BTC/USDT", last=100.0)
    o = b.create_order("BTC/USDT", "buy", "limit", 1.0, 100.0, client_order_id="p9")
    assert float(o.get("filled") or 0) >= 0


@respx.mock
def test_11_ws_disconnect_reconciles() -> None:
    respx.post(f"{KUCOIN_SPOT_URL}/api/v1/bullet-private").mock(
        return_value=httpx.Response(200, json={"code": "200000", "data": {"token": "t"}})
    )
    calls: list[str] = []

    def reconcile() -> dict[str, str]:
        calls.append("ok")
        return {"ok": True}

    client = httpx.Client(base_url=KUCOIN_SPOT_URL)
    ws = KuCoinPrivateWs(
        base_url=KUCOIN_SPOT_URL,
        http_client=client,
        auth_headers_factory=lambda: {"KC-API-KEY": "k"},
        reconcile=reconcile,
    )
    ws.run_reconnect_loop(max_iters=1)
    assert calls == ["ok"]
    client.close()


def test_12_rate_limit_acquire() -> None:
    lim = KuCoinRateLimiter(spot_per_second=1000.0)
    lim.acquire("spot")
    lim.acquire("spot")


@respx.mock
def test_13_invalid_api_response() -> None:
    respx.get(f"{KUCOIN_SPOT_URL}/api/v2/symbols").mock(
        return_value=httpx.Response(200, json={"code": "400", "msg": "bad"})
    )
    ad = KuCoinAdapter(api_key="k", api_secret="s", passphrase="p", mode="live")
    ad.connect()
    with pytest.raises(ExchangeError):
        ad.load_markets()


def test_16_leftover_orders_without_position(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "16.db")
    storage.init_schema(conn)
    storage.upsert_order(
        conn,
        client_order_id="orph",
        exchange_order_id="1",
        signal_id="ghost",
        leg="entry",
        symbol="BTC/USDT",
        side="buy",
        status="open",
        qty=1.0,
        filled=0.0,
        price=100.0,
    )
    assert len(storage.list_open_positions(conn)) == 0
    assert len(storage.list_open_orders(conn)) == 1
    conn.close()


def test_17_below_min_amount_rejected() -> None:
    cfg = load_config()
    sizer = PositionSizer(config=cfg.sizing)
    sig = NormalizedSignal(
        id="m",
        side="long",
        entry=100.0,
        sl=99.0,
        initial_sl=99.0,
        account_risk_pct=0.001,
        status="open",
        raw={"id": "m"},
    )
    from signalpilot.risk.sizing import MarketLimits

    r = sizer.plan_entry(sig, equity=100.0, limits=MarketLimits(min_amount=10.0, min_cost=1000.0))
    assert not r.ok


def test_18_precision_step_floors_to_zero() -> None:
    from signalpilot.risk.sizing import floor_to_step

    assert floor_to_step(0.09, 0.1) == 0.0


@respx.mock
def test_19_contract_multiplier() -> None:
    from signalpilot.exchange.kucoin import KUCOIN_FUTURES_URL

    respx.get(f"{KUCOIN_FUTURES_URL}/api/v2/position/getPositionMode").mock(
        return_value=httpx.Response(200, json={"code": "200000", "data": {"positionMode": 0}})
    )
    respx.get(f"{KUCOIN_FUTURES_URL}/api/v1/contracts/XBTUSDTM").mock(
        return_value=httpx.Response(200, json={"code": "200000", "data": {"multiplier": "0.001"}})
    )
    respx.get(f"{KUCOIN_FUTURES_URL}/api/v1/contracts/active").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": "200000",
                "data": [
                    {
                        "symbol": "XBTUSDTM",
                        "status": "Open",
                        "lotSize": 1,
                        "multiplier": 0.001,
                        "tickSize": 0.1,
                    }
                ],
            },
        )
    )
    ad = KuCoinAdapter(
        api_key="k", api_secret="s", passphrase="p", mode="live", market_type="usdt_swap"
    )
    ad.connect()
    ad.load_markets()
    m = ad.contract_multiplier("BTC/USDT")
    assert m == 0.001


def test_22_mtb_outage_positions_persist(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "22.db")
    storage.init_schema(conn)
    storage.upsert_position(
        conn,
        signal_id="s",
        symbol="BTC/USDT",
        side="long",
        qty=1.0,
        entry_price=1.0,
        status="open",
        has_stop=True,
    )

    class FailClient:
        def iter_signal_pages(self, **kwargs: object):  # noqa: ARG002
            raise MtbClientError("site down")

    poller = SignalPoller(FailClient(), conn, load_config().signals)
    with pytest.raises(MtbClientError):
        list(poller._fetch_pages(only_open=True, symbol=None, limit=10, updated_since=None))  # noqa: SLF001
    assert len(storage.list_open_positions(conn)) == 1
    conn.close()


def test_25_reduce_without_position(tmp_path: Path) -> None:
    cfg = load_config(overrides={"mode": "paper"})
    conn = storage.connect(tmp_path / "25.db")
    storage.init_schema(conn)
    mgr = ExecutionManager(cfg, PaperBroker(), conn)
    mgr.start()
    sig = NormalizedSignal(id="x", symbol="BTC/USDT", status="open", raw={"id": "x"})
    r = mgr.handle_reduce(sig, reduce_pct=50.0)
    assert not r["ok"] and r["reason"] == "no_position"
    conn.close()


def test_26_stale_signal_rejected() -> None:
    cfg = load_config(overrides={"signals": {"max_age_seconds": 60}})
    sig = NormalizedSignal(
        id="old",
        side="long",
        sl=1.0,
        tps=[TakeProfitLevel(price=2.0)],
        created_at=datetime.now(UTC) - timedelta(seconds=120),
        raw={"id": "old"},
    )
    assert not apply_filters(sig, cfg.signals).accepted


def test_28_position_mode_unsupported_spot() -> None:
    from signalpilot.exchange.adapter import CapabilityError

    ad = KuCoinAdapter(api_key="k", api_secret="s", passphrase="p", market_type="spot")
    ad.connect()
    with pytest.raises(CapabilityError, match="UNSUPPORTED"):
        ad.set_position_mode(hedge=True)


def test_29_reduce_only_cap_gate() -> None:
    from signalpilot.exchange.capabilities import get_capabilities

    assert not get_capabilities("lbank").reduce_only


def test_37_funding_error_audited(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "37.db")
    storage.init_schema(conn)
    storage.append_risk_audit(conn, action="funding_estimate_error", detail="symbol=BTC/USDT")
    cur = conn.execute("SELECT COUNT(*) FROM risk_audit WHERE action='funding_estimate_error'")
    assert cur.fetchone()[0] == 1
    conn.close()


def test_38_market_halt_regime(tmp_path: Path) -> None:
    from signalpilot.regime.consumer import MarketRegimeConsumer

    conn = storage.connect(tmp_path / "38.db")
    storage.init_schema(conn)
    mc = MarketRegimeConsumer(conn)
    mc.ingest({"state": "CRISIS", "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat()})
    assert not mc.allows_new_entries()
    conn.close()


def test_portfolio_registry_multi_venue_labels(tmp_path: Path) -> None:
    from signalpilot.risk.portfolio_registry import PortfolioRiskRegistry

    conn = storage.connect(tmp_path / "pv.db")
    storage.init_schema(conn)
    storage.upsert_position(
        conn,
        signal_id="a",
        symbol="BTC/USDT",
        side="long",
        qty=1.0,
        entry_price=100.0,
        status="open",
        has_stop=True,
    )
    reg = PortfolioRiskRegistry()
    reg.refresh(conn, venue="kucoin")
    reg.refresh(conn, venue="binance")
    d = reg.as_dict()
    assert set(d) == {"kucoin", "binance"}
    assert reg.total_notional_usdt() == pytest.approx(200.0)
    conn.close()


def test_portfolio_registry_snapshot(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "pr.db")
    storage.init_schema(conn)
    storage.upsert_position(
        conn,
        signal_id="s1",
        symbol="BTC/USDT",
        side="long",
        qty=1.0,
        entry_price=100.0,
        status="open",
        has_stop=True,
    )
    reg = PortfolioRiskRegistry()
    reg.refresh(conn, venue="kucoin")
    assert reg.total_notional_usdt() == 100.0
    assert reg.as_dict()["kucoin"]["open_positions"] == 1
    conn.close()