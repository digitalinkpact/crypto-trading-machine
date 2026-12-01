"""Per-invocation execution diagnostics shared without mutable global state."""
from contextvars import ContextVar
from dataclasses import dataclass
import logging
from typing import Protocol


current_execution: ContextVar[dict | None] = ContextVar("current_execution", default=None)
log = logging.getLogger(__name__)


@dataclass
class PositionGuard:
    store: "PositionGuardStore"
    name: str
    owner: str
    quarantined: bool = False

    def begin(self, operation: str, client_order_id: str | None) -> None:
        if self.quarantined:
            raise RuntimeError("managed position is quarantined")
        self.store.note_managed_position_operation(
            self.name, self.owner, operation=operation, client_order_id=client_order_id
        )

    def quarantine(self, reason: str, client_order_id: str | None = None) -> None:
        self.quarantined = True
        self.store.quarantine_managed_position(
            self.name, self.owner, reason=reason, client_order_id=client_order_id
        )
        log.critical("managed position quarantined: %s (%s)", self.name, reason)


class PositionGuardStore(Protocol):
    def note_managed_position_operation(
        self, name: str, owner: str, *, operation: str, client_order_id: str | None
    ) -> None: ...

    def quarantine_managed_position(
        self, name: str, owner: str, *, reason: str, client_order_id: str | None = None
    ) -> None: ...


position_guards: ContextVar[dict[str, PositionGuard] | None] = ContextVar(
    "position_guards", default=None
)


def quarantine_position(symbol: str, reason: str, client_order_id: str | None = None) -> None:
    guard = (position_guards.get() or {}).get(symbol.upper())
    if guard is not None and not guard.quarantined:
        guard.quarantine(reason, client_order_id)


def position_is_quarantined(symbol: str) -> bool:
    guard = (position_guards.get() or {}).get(symbol.upper())
    return bool(guard is not None and guard.quarantined)


def record_error(stage: str, error: BaseException) -> None:
    execution = current_execution.get()
    if execution is not None:
        execution["errors"].append({"stage": stage, "type": type(error).__name__})