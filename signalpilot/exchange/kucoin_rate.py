"""KuCoin rate-limit pools (account / IP) — token bucket per pool."""

from __future__ import annotations

import threading
import time


class KuCoinRateLimiter:
    def __init__(
        self,
        *,
        spot_per_second: float = 10.0,
        futures_per_second: float = 5.0,
        min_interval: float = 0.1,
    ) -> None:
        self._pools = {
            "spot": spot_per_second,
            "futures": futures_per_second,
            "private": min(spot_per_second, futures_per_second),
            # Public market data (shares the IP limit with private calls).
            "public": min(spot_per_second, futures_per_second, 3.0),
        }
        self._tokens = dict.fromkeys(self._pools, 0.0)
        self._updated = dict.fromkeys(self._pools, time.monotonic())
        self._last_acquire = dict.fromkeys(self._pools, 0.0)
        self._paused_until = dict.fromkeys(self._pools, 0.0)
        self._min_interval = min_interval
        self._lock = threading.Lock()

    def pause(self, pool: str, seconds: float) -> None:
        key = pool if pool in self._pools else "private"
        until = time.monotonic() + max(0.0, seconds)
        with self._lock:
            self._paused_until[key] = max(self._paused_until[key], until)

    def acquire(self, pool: str = "private") -> None:
        key = pool if pool in self._pools else "private"
        while True:
            with self._lock:
                now = time.monotonic()
                paused = self._paused_until.get(key, 0.0)
                if now < paused:
                    wait_pause = paused - now
                else:
                    wait_pause = 0.0
                since_last = now - self._last_acquire.get(key, 0.0)
                wait_gap = max(0.0, self._min_interval - since_last)
                rate = self._pools[key]
                elapsed = now - self._updated[key]
                self._updated[key] = now
                self._tokens[key] = min(rate, self._tokens[key] + elapsed * rate)
                if wait_pause > 0 or wait_gap > 0:
                    wait = max(wait_pause, wait_gap)
                elif self._tokens[key] >= 1.0:
                    self._tokens[key] -= 1.0
                    self._last_acquire[key] = time.monotonic()
                    return
                else:
                    wait = (1.0 - self._tokens[key]) / rate if rate else 0.1
            time.sleep(max(wait, 0.001))
