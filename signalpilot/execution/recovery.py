"""Restart reconcile: local rows vs exchange open orders/positions.

Phase 0: stub. Phase 4 implements orphan detection and unprotected-position repair.
"""

from __future__ import annotations


def reconcile_on_startup() -> None:
    """Load sqlite + exchange state and repair inconsistencies — Phase 4."""
    raise NotImplementedError("Phase 4: recovery / reconcile")
