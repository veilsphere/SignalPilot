"""Refreshable increment cache covers every venue the adapter can load."""

from __future__ import annotations

from pathlib import Path

from signalpilot.exchange.adapter import MarketInfo
from signalpilot.exchange.markets_cache import (
    MarketsCache,
    extract_from_ccxt_market,
    increment_string_from_precision,
    snapshot_path,
)
from signalpilot.exchange.precision import snap_amount_for_market, snap_market_price


class _FakeAdapter:
    def __init__(self, markets: dict[str, MarketInfo]) -> None:
        self._markets = dict(markets)
        self.loads = 0

    def load_markets(self) -> dict[str, MarketInfo]:
        self.loads += 1
        return dict(self._markets)


def test_snapshot_contains_ethfi_kucoin_increments() -> None:
    cache = MarketsCache(Path("/tmp/does-not-exist-markets.json"), snapshot=snapshot_path())
    cache.load()
    rec = cache.get("kucoin", "spot", "ETHFI/USDT")
    assert rec is not None
    assert rec.amount_increment == "0.01"
    assert rec.price_increment == "0.0001"
    assert rec.min_amount == "1"


def test_cache_refresh_and_missing_increment_is_honest(tmp_path: Path) -> None:
    ethfi = MarketInfo(
        symbol="ETHFI/USDT",
        base="ETHFI",
        quote="USDT",
        amount_increment="0.01",
        price_increment="0.0001",
        min_amount=1.0,
    )
    btc = MarketInfo(
        symbol="BTC/USDT",
        base="BTC",
        quote="USDT",
        amount_increment="0.00000001",
        price_increment="0.1",
        min_amount=0.00001,
    )
    adapter = _FakeAdapter({"ETHFI/USDT": ethfi, "BTC/USDT": btc})
    cache = MarketsCache(tmp_path / "markets-cache.json", snapshot=tmp_path / "no-snapshot.json")
    written = cache.refresh_from_adapter(adapter, venue="kucoin", market_type="spot")
    assert written >= 2
    rec = cache.get("kucoin", "spot", "ETHFI/USDT")
    assert rec is not None and rec.amount_increment == "0.01"
    info = rec.to_market_info()
    assert snap_amount_for_market(19.214315, info).amount == 19.21
    px = snap_market_price(1.23456, price_step=rec.price_increment, side="long", kind="stop")
    assert px.price == 1.2345

    empty = MarketInfo(symbol="FOO/USDT", base="FOO", quote="USDT")
    cache.put_from_info(venue="kucoin", market_type="spot", info=empty, source="test")
    gap = cache.get("kucoin", "spot", "FOO/USDT")
    assert gap is not None and not gap.has_amount_increment()


def test_ensure_market_fetches_when_missing_and_keeps_other_venues(tmp_path: Path) -> None:
    bitunix_info = MarketInfo(
        symbol="ETH/USDT",
        base="ETH",
        quote="USDT",
        amount_increment=increment_string_from_precision(4),
        price_increment=increment_string_from_precision(2),
        min_amount=0.0001,
    )
    assert bitunix_info.amount_increment == "0.0001"
    assert bitunix_info.price_increment == "0.01"
    adapter = _FakeAdapter({"ETH/USDT": bitunix_info})
    cache = MarketsCache(tmp_path / "markets-cache.json", snapshot=tmp_path / "none.json")
    rec = cache.ensure_market(
        venue="bitunix",
        market_type="spot",
        symbol="ETH/USDT",
        loader=adapter.load_markets,
    )
    assert rec is not None and rec.amount_increment == "0.0001"
    assert adapter.loads == 1
    # Cached fresh hit does not reload.
    again = cache.ensure_market(
        venue="bitunix",
        market_type="spot",
        symbol="ETH/USDT",
        loader=adapter.load_markets,
    )
    assert again is not None and adapter.loads == 1


def test_ccxt_extractor_prefers_venue_info_fields() -> None:
    market = {
        "symbol": "ETHFI/USDT",
        "base": "ETHFI",
        "quote": "USDT",
        "precision": {"amount": 8, "price": 8},  # would be wrong if preferred
        "limits": {"amount": {"min": 0.00000001}, "cost": {"min": 0}},
        "info": {
            "baseIncrement": "0.01",
            "priceIncrement": "0.0001",
            "baseMinSize": "1",
            "quoteMinSize": "0.1",
            "quoteIncrement": "0.0001",
        },
    }
    extracted = extract_from_ccxt_market(market)
    assert extracted["amount_increment"] == "0.01"
    assert extracted["price_increment"] == "0.0001"
    assert extracted["min_amount"] == "1"
    assert extracted["quote_increment"] == "0.0001"


def test_write_snapshot_is_regenerable(tmp_path: Path) -> None:
    cache = MarketsCache(tmp_path / "live.json", snapshot=tmp_path / "snap.json")
    cache.put_from_info(
        venue="kucoin",
        market_type="spot",
        info=MarketInfo(
            symbol="ETHFI/USDT",
            base="ETHFI",
            quote="USDT",
            amount_increment="0.01",
            price_increment="0.0001",
            min_amount=1,
        ),
        source="test",
    )
    dest = cache.write_snapshot()
    assert dest.is_file()
    reloaded = MarketsCache(tmp_path / "other.json", snapshot=dest)
    reloaded.load()
    rec = reloaded.get("kucoin", "spot", "ETHFI/USDT")
    assert rec is not None and rec.amount_increment == "0.01"
