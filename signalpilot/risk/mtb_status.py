"""MTB Guardian / channel status helpers (no imports from signals package)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def mtb_guardian_blocked(
    *,
    channel: str | None = None,
    status: str | None = None,
    raw: Mapping[str, Any] | None = None,
) -> str | None:
    """Honor MTB Guardian / channel status when the ext API exposes it."""
    payload = raw or {}
    for key in (
        "guardian_status",
        "guardianStatus",
        "guardian_state",
        "guardianState",
        "mtb_guardian",
        "guardian",
    ):
        value = payload.get(key)
        if value is None:
            continue
        if isinstance(value, bool):
            if value is False:
                return "mtb_guardian_blocked"
            continue
        text = str(value).strip().lower()
        if text in {"", "ok", "allow", "allowed", "active", "pass", "none", "null"}:
            continue
        if text in {
            "block",
            "blocked",
            "deny",
            "denied",
            "pause",
            "paused",
            "halt",
            "halted",
            "kill",
        }:
            return "mtb_guardian_blocked"
        if "block" in text or "pause" in text or "halt" in text or "deny" in text:
            return "mtb_guardian_blocked"
    for key in (
        "guardian_blocked",
        "guardianBlocked",
        "blocked_by_guardian",
        "is_guardian_blocked",
    ):
        if payload.get(key) is True:
            return "mtb_guardian_blocked"
    ch = str(channel or payload.get("channel") or "").strip().lower()
    if ch in {"paused", "halted", "blocked", "guardian"}:
        return "mtb_channel_blocked"
    st = str(status or payload.get("status") or "").strip().lower()
    if st in {"paused", "halted", "blocked", "guardian_block"}:
        return "mtb_channel_blocked"
    return None
