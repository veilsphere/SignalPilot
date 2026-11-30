"""KuCoin rate-limit pools (account / IP) — token bucket per pool."""

from __future__ import annotations

import threading
import time


class KuCoinRateLimiter:
    def __init__(self, *, spot_per_second: float = 10.0, futures_per_second: float = 5.0) -> None:
        self._pools = {
            "spot": spot_per_second,
            "futures": futures_per_second,
            "private": min(spot_per_second, futures_per_second),
        }
        self._tokens = dict.fromkeys(self._pools, 0.0)
        self._updated = dict.fromkeys(self._pools, time.monotonic())
        self._lock = threading.Lock()

    def acquire(self, pool: str = "private") -> None:
        key = pool if pool in self._pools else "private"
        while True:
            with self._lock:
                now = time.monotonic()
                rate = self._pools[key]
                elapsed = now - self._updated[key]
                self._updated[key] = now
                self._tokens[key] = min(rate, self._tokens[key] + elapsed * rate)
                if self._tokens[key] >= 1.0:
                    self._tokens[key] -= 1.0
                    return
                wait = (1.0 - self._tokens[key]) / rate if rate else 0.1
            time.sleep(max(wait, 0.001))