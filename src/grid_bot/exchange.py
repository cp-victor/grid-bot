from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from grid_bot.engine import CounterIntent, DeliveryStatus, GridEngine
from grid_bot.models import OrderSpec


class ExchangeError(RuntimeError):
    pass


class AmbiguousPlacementError(ExchangeError):
    """The caller does not know whether the exchange accepted the order."""


class DefinitivePlacementError(ExchangeError):
    """The exchange conclusively rejected the order."""


class ReconciliationUnavailable(ExchangeError):
    """Remote truth cannot currently be queried safely."""


class RemoteOrderStatus(StrEnum):
    OPEN = "open"
    FILLED = "filled"
    CANCELED = "canceled"
    REJECTED = "rejected"

    @property
    def proves_acceptance(self) -> bool:
        return self in {RemoteOrderStatus.OPEN, RemoteOrderStatus.FILLED}


@dataclass(frozen=True, slots=True)
class PlacementAcknowledgement:
    exchange_order_id: str


@dataclass(frozen=True, slots=True)
class RemoteOrder:
    client_order_id: str
    exchange_order_id: str
    status: RemoteOrderStatus


class ExchangeGateway(Protocol):
    def place_order(self, order: OrderSpec) -> PlacementAcknowledgement: ...

    def find_order_by_client_id(self, client_order_id: str) -> RemoteOrder | None: ...


class CounterOrderDispatcher:
    """Delivers durable intents without blindly retrying ambiguous requests."""

    def __init__(self, engine: GridEngine, exchange: ExchangeGateway) -> None:
        self.engine = engine
        self.exchange = exchange

    def dispatch(self, intent_id: str) -> None:
        intent = self.engine.counter_intents[intent_id]
        if intent.status in {
            DeliveryStatus.REST_ACCEPTED,
            DeliveryStatus.CONFIRMED,
            DeliveryStatus.BLOCKED,
        }:
            return

        if intent.status is DeliveryStatus.RETRYABLE and self._reconcile_before_retry(intent):
            return

        blockers = self.engine.self_cross_blockers(intent.order)
        if blockers:
            blocker_ids = ", ".join(order.spec.client_order_id for order in blockers)
            self.engine.record_submission_deferred(
                intent_id,
                f"self-cross guard waiting for own opposing order(s): {blocker_ids}",
            )
            return

        try:
            acknowledgement = self.exchange.place_order(intent.order)
        except AmbiguousPlacementError as error:
            self.engine.record_submission_failure(intent_id, str(error))
        except DefinitivePlacementError as error:
            self.engine.record_submission_rejection(intent_id, str(error))
        else:
            self.engine.record_rest_acceptance(
                intent_id,
                acknowledgement.exchange_order_id,
            )

    def _reconcile_before_retry(self, intent: CounterIntent) -> bool:
        """Return true when no new placement should be attempted."""
        try:
            remote = self.exchange.find_order_by_client_id(intent.order.client_order_id)
        except ReconciliationUnavailable:
            return True

        if remote is None:
            # The adapter must only return None when the exchange has
            # authoritatively answered "missing", not on network failure.
            return False
        if remote.status.proves_acceptance:
            self.engine.record_rest_acceptance(intent.intent_id, remote.exchange_order_id)
            self.engine.record_order_confirmation(intent.intent_id, remote.exchange_order_id)
            return True

        self.engine.record_submission_rejection(
            intent.intent_id,
            f"remote order is terminal: {remote.status}",
        )
        return True
