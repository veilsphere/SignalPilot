"""Order/position lifecycle manager."""

from signalpilot.execution.idempotency import make_client_order_id

__all__ = [
    "ExecutionManager",
    "make_client_order_id",
    "reconcile_on_startup",
]


def __getattr__(name: str):
    if name == "ExecutionManager":
        from signalpilot.execution.manager import ExecutionManager

        return ExecutionManager
    if name == "reconcile_on_startup":
        from signalpilot.execution.recovery import reconcile_on_startup

        return reconcile_on_startup
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
