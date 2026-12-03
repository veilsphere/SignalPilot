"""Test isolation: the CLI loads ``.env`` at startup and mutates ``os.environ``.

Disable the implicit ``./.env`` read for every test (a developer's real .env must never
leak into tests) and restore the environment afterwards.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest

pytest_plugins = ["tests.test_reconciler"]


@pytest.fixture(autouse=True)
def _isolate_env_file() -> Iterator[None]:
    snapshot = dict(os.environ)
    os.environ["SIGNALPILOT_ENV_FILE"] = ""  # empty = do not load any .env
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(snapshot)
