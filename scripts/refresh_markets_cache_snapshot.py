#!/usr/bin/env python3
"""Regenerate signalpilot/exchange/markets_cache_snapshot.json from public venue data.

This does not replace the runtime data/markets-cache.json, which the worker
refreshes from the connected exchange. Run from the repo root.

Currently seeds KuCoin spot public symbols (no API keys). Other venues are
filled at runtime when their adapter load_markets() succeeds.
"""
from __future__ import annotations

import json
import sys
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from signalpilot.exchange.markets_cache import MarketsCache, increment_string  # noqa: E402


def _iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def fetch_kucoin_spot(cache: MarketsCache) -> int:
    url = "https://api.kucoin.com/api/v2/symbols"
    with urllib.request.urlopen(url, timeout=30) as resp:  # noqa: S310
        payload = json.loads(resp.read().decode("utf-8"))
    rows = payload.get("data") or []
    now = _iso()
    n = 0
    for item in rows:
        if not item.get("enableTrading"):
            continue
        symbol = f"{item['baseCurrency']}/{item['quoteCurrency']}"
        from signalpilot.exchange.markets_cache import CachedMarket

        cache.put(
            CachedMarket(
                venue="kucoin",
                market_type="spot",
                symbol=symbol,
                amount_increment=increment_string(item.get("baseIncrement")),
                price_increment=increment_string(item.get("priceIncrement")),
                min_amount=increment_string(item.get("baseMinSize")),
                min_cost=increment_string(item.get("quoteMinSize")),
                quote_increment=increment_string(item.get("quoteIncrement")),
                fetched_at=now,
                source="kucoin.spot.api.v2.symbols",
            )
        )
        n += 1
    return n


def main() -> int:
    dest = ROOT / "signalpilot" / "exchange" / "markets_cache_snapshot.json"
    cache = MarketsCache(ROOT / "data" / "markets-cache.snapshot-build.json", snapshot=dest)
    cache.load(seed_snapshot=False)
    n = fetch_kucoin_spot(cache)
    cache.write_snapshot(dest)
    print(f"wrote {n} KuCoin spot markets to {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
