"""Serialize exchange adapter mutations per process (Phase 2)."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TypeVar

T = TypeVar("T")

_lock = threading.RLock()


@contextmanager
def adapter_order_lock() -> Iterator[None]:
    """Hold while placing, amending, or canceling orders."""
    _lock.acquire()
    try:
        yield
    finally:
        _lock.release()


def with_adapter_lock(fn: Callable[..., T]) -> Callable[..., T]:
    def wrapped(*args: object, **kwargs: object) -> T:
        with adapter_order_lock():
            return fn(*args, **kwargs)

    return wrapped
