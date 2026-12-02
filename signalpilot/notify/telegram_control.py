"""Optional execution control surface for Telegram (no network)."""

from __future__ import annotations

from typing import Any, Protocol

from signalpilot.emergency.engine import EmergencyLevel


class ExecutionControl(Protocol):
    def pause(self) -> None: ...

    def resume(self) -> None: ...

    @property
    def emergency(self) -> Any: ...

    @property
    def config(self) -> Any: ...

    @property
    def adapter(self) -> Any: ...


class ManagerExecutionControl:
    def __init__(self, manager: ExecutionControl) -> None:
        self._manager = manager

    def pause(self) -> None:
        self._manager.pause()

    def apply_emergency_l2(self) -> bool:
        fired = self._manager.emergency.trigger(
            EmergencyLevel.level_2,
            reason="telegram_emergency",
            detail="operator",
            trigger_key="telegram:emergency",
        )
        if fired:
            self._manager.emergency.apply_actions(
                self._manager.adapter,
                l3_reduce_pct=self._manager.config.emergency.l3_reduce_pct,
                market_type=self._manager.config.exchange.market_type,
                auto_apply_l3=False,
            )
        return fired

    def stop_all(self, *, actor: str, source: str) -> dict[str, object]:
        from signalpilot.execution.operator_close import stop_all_open_trades

        return stop_all_open_trades(
            cfg=self._manager.config,
            conn=self._manager.conn,
            actor=actor,
            source=source,
            manager=self._manager,
        )

    def resume(self) -> bool:
        from signalpilot.execution.entry_halt import resume_new_entries

        result = resume_new_entries(self._manager.conn, actor="admin", source="telegram")
        if not result.get("ok"):
            return False
        try:
            self._manager.start()
        except RuntimeError:
            return False
        return True

    def close_signal(self, signal_id: str, *, actor: str, source: str) -> dict[str, object]:

        from signalpilot.execution.operator_close import close_open_signal

        return close_open_signal(
            cfg=self._manager.config,
            conn=self._manager.conn,
            signal_id=signal_id,
            actor=actor,
            source=source,
            manager=self._manager,
        )

