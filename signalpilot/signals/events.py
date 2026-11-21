"""Internal signal events emitted by the poller / webhook path."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from signalpilot.signals.models import NormalizedSignal

SignalEventKind = Literal[
    "SignalOpened",
    "SignalUpdated",
    "SignalTargetHit",
    "SignalClosed",
    "SignalCancelled",
    "SignalDisappearedFromOpenList",
    "SignalSkipped",
]


@dataclass(frozen=True)
class SignalEvent:
    kind: SignalEventKind
    signal: NormalizedSignal
    inferred: bool = False
    reason: str | None = None
    event_id: str | None = None


SignalEventHandler = Callable[[SignalEvent], None]
