from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from typing import Any

from grid_bot.grid import GridPlan
from grid_bot.models import (
    LiquidityRole,
    OrderSpec,
    Side,
    deterministic_client_order_id,
)


class EngineError(RuntimeError):
    """Base error for a state transition that must not be applied."""


class UnknownOrderError(EngineError):
    pass


class InvalidExecutionError(EngineError):
    pass


class OrderLifecycle(StrEnum):
    PLANNED = "planned"
    SUBMITTED = "submitted"
    RESTING = "resting"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    CANCELED = "canceled"


class DeliveryStatus(StrEnum):
    PENDING = "pending"
    DEFERRED = "deferred"
    RETRYABLE = "retryable"
    REST_ACCEPTED = "rest_accepted"
    CONFIRMED = "confirmed"
    BLOCKED = "blocked"
    CANCELED = "canceled"


class FillDisposition(StrEnum):
    DUPLICATE_IGNORED = "duplicate_ignored"
    COUNTER_CREATED = "counter_created"
    DUST_ACCUMULATED = "dust_accumulated"
    HALTED_FILL_RECORDED = "halted_fill_recorded"


@dataclass(frozen=True, slots=True)
class Execution:
    execution_id: str
    client_order_id: str
    side: Side
    price: Decimal
    quantity: Decimal
    timestamp_ms: int
    liquidity_role: LiquidityRole = LiquidityRole.UNKNOWN
    fee: Decimal = Decimal(0)


@dataclass(slots=True)
class ManagedOrder:
    spec: OrderSpec
    filled_quantity: Decimal = Decimal(0)
    lifecycle: OrderLifecycle = OrderLifecycle.PLANNED
    exchange_order_id: str | None = None

    @property
    def remaining_quantity(self) -> Decimal:
        return self.spec.quantity - self.filled_quantity


@dataclass(slots=True)
class CounterIntent:
    intent_id: str
    order: OrderSpec
    source_execution_ids: tuple[str, ...]
    status: DeliveryStatus = DeliveryStatus.PENDING
    attempts: int = 0
    last_error: str | None = None
    exchange_order_id: str | None = None


@dataclass(slots=True)
class DustBucket:
    side: Side
    price: Decimal
    quantity: Decimal = Decimal(0)
    execution_ids: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class FillResult:
    disposition: FillDisposition
    counter_intent_id: str | None = None


class GridEngine:
    """Pure state machine; it never performs network or database I/O itself."""

    def __init__(self, plan: GridPlan) -> None:
        self.plan = plan
        self.orders: dict[str, ManagedOrder] = {
            order.client_order_id: ManagedOrder(order) for order in plan.orders
        }
        self.counter_intents: dict[str, CounterIntent] = {}
        self.processed_execution_ids: set[str] = set()
        self.dust_buckets: dict[str, DustBucket] = {}
        self.net_position = Decimal(0)
        self.maker_filled_quantity = Decimal(0)
        self.taker_filled_quantity = Decimal(0)
        self.unknown_role_filled_quantity = Decimal(0)
        self.paid_fees = Decimal(0)
        self.halted = False
        self.halt_reason: str | None = None
        self.post_halt_executions: list[str] = []

    def process_execution(self, execution: Execution) -> FillResult:
        # Snapshot replay and websocket duplication must be harmless, even
        # after a halt or restart.
        if execution.execution_id in self.processed_execution_ids:
            return FillResult(FillDisposition.DUPLICATE_IGNORED)

        managed = self.orders.get(execution.client_order_id)
        if managed is None:
            raise UnknownOrderError(f"unknown client order id {execution.client_order_id}")
        self._validate_execution(execution, managed)

        # A halted engine still records late exchange truth, but an active
        # engine must validate the resulting counter before changing any
        # position, lifecycle, fee or idempotency state.
        counter: tuple[Side, Decimal] | None = None
        if not self.halted:
            counter = self._counter_coordinates(execution, managed)

        # All validation happens before mutation, so a rejected event leaves
        # no half-applied position or idempotency marker.
        new_filled = managed.filled_quantity + execution.quantity
        managed.filled_quantity = new_filled
        managed.lifecycle = (
            OrderLifecycle.FILLED
            if new_filled == managed.spec.quantity
            else OrderLifecycle.PARTIALLY_FILLED
        )
        self.processed_execution_ids.add(execution.execution_id)
        self.net_position += execution.side.position_sign * execution.quantity
        if execution.liquidity_role is LiquidityRole.MAKER:
            self.maker_filled_quantity += execution.quantity
        elif execution.liquidity_role is LiquidityRole.TAKER:
            self.taker_filled_quantity += execution.quantity
        else:
            self.unknown_role_filled_quantity += execution.quantity
        self.paid_fees += execution.fee

        if self.halted:
            self.post_halt_executions.append(execution.execution_id)
            return FillResult(FillDisposition.HALTED_FILL_RECORDED)

        if counter is None:  # pragma: no cover - narrowed by the branch above
            raise EngineError("active execution is missing counter coordinates")
        counter_side, counter_price = counter

        key = f"{counter_side}:{counter_price}"
        bucket = self.dust_buckets.setdefault(key, DustBucket(counter_side, counter_price))
        bucket.quantity += execution.quantity
        bucket.execution_ids.append(execution.execution_id)

        if bucket.quantity < self.plan.instrument.minimum_order_size:
            return FillResult(FillDisposition.DUST_ACCUMULATED)

        source_ids = tuple(bucket.execution_ids)
        intent_id = deterministic_client_order_id(
            f"counter:{managed.spec.client_order_id}:{counter_side}:{counter_price}:"
            + ":".join(source_ids)
        )
        counter_order = OrderSpec(
            client_order_id=intent_id,
            symbol=self.plan.config.symbol,
            side=counter_side,
            limit_price=counter_price,
            quantity=bucket.quantity,
            # This remains false until the product requirement confirms that
            # counter orders must only reduce a one-way position.
            reduce_only=False,
            post_only=True,
        )
        intent = CounterIntent(intent_id, counter_order, source_ids)
        self.counter_intents[intent_id] = intent
        # Register before network submission. A websocket fill can race the
        # HTTP response and must still resolve to a known managed order.
        self.orders[intent_id] = ManagedOrder(counter_order)
        del self.dust_buckets[key]
        return FillResult(FillDisposition.COUNTER_CREATED, intent_id)

    def _counter_coordinates(
        self, execution: Execution, managed: ManagedOrder
    ) -> tuple[Side, Decimal]:
        counter_side = execution.side.opposite
        counter_price = (
            managed.spec.limit_price + self.plan.config.spacing
            if execution.side is Side.BUY
            else managed.spec.limit_price - self.plan.config.spacing
        )
        if counter_price <= 0:
            raise InvalidExecutionError("counter price would not be positive")
        return counter_side, counter_price

    def _validate_execution(self, execution: Execution, managed: ManagedOrder) -> None:
        if execution.quantity <= 0 or execution.price <= 0:
            raise InvalidExecutionError("execution price and quantity must be positive")
        if not self.plan.instrument.is_size_aligned(execution.quantity):
            raise InvalidExecutionError("execution quantity violates instrument precision")
        if execution.side is not managed.spec.side:
            raise InvalidExecutionError("execution side differs from managed order")
        if execution.quantity > managed.remaining_quantity:
            raise InvalidExecutionError("execution exceeds remaining order quantity")
        # A fill may race a cancellation or its TRADE message may arrive after
        # the ORDER/CANCELLED update. Remote execution truth still wins.

    def submission_candidates(self) -> tuple[CounterIntent, ...]:
        return tuple(
            intent
            for intent in self.counter_intents.values()
            if intent.status
            in {DeliveryStatus.PENDING, DeliveryStatus.DEFERRED, DeliveryStatus.RETRYABLE}
        )

    def self_cross_blockers(self, order: OrderSpec) -> tuple[ManagedOrder, ...]:
        """Return own live orders that would match the candidate order."""
        active = {
            OrderLifecycle.PLANNED,
            OrderLifecycle.SUBMITTED,
            OrderLifecycle.RESTING,
            OrderLifecycle.PARTIALLY_FILLED,
        }
        return tuple(
            managed
            for managed in self.orders.values()
            if managed.spec.side is order.side.opposite
            and managed.remaining_quantity > 0
            and managed.lifecycle in active
            and (
                managed.spec.limit_price >= order.limit_price
                if order.side is Side.SELL
                else managed.spec.limit_price <= order.limit_price
            )
        )

    def record_submission_deferred(self, intent_id: str, reason: str) -> None:
        intent = self.counter_intents[intent_id]
        if intent.status not in {
            DeliveryStatus.PENDING,
            DeliveryStatus.DEFERRED,
            DeliveryStatus.RETRYABLE,
        }:
            raise EngineError("cannot defer an already acknowledged counter order")
        intent.status = DeliveryStatus.DEFERRED
        intent.last_error = reason

    def record_submission_failure(self, intent_id: str, error: str) -> None:
        intent = self.counter_intents[intent_id]
        if intent.status in {DeliveryStatus.REST_ACCEPTED, DeliveryStatus.CONFIRMED}:
            raise EngineError("cannot fail an already acknowledged counter order")
        intent.attempts += 1
        intent.last_error = error
        intent.status = DeliveryStatus.RETRYABLE

    def record_submission_rejection(self, intent_id: str, error: str) -> None:
        intent = self.counter_intents[intent_id]
        intent.attempts += 1
        intent.last_error = error
        intent.status = DeliveryStatus.BLOCKED
        self.halt(f"counter order {intent_id} rejected: {error}")

    def record_rest_acceptance(self, intent_id: str, exchange_order_id: str) -> None:
        """Record Extended's initial REST acceptance, not book confirmation."""
        intent = self.counter_intents[intent_id]
        if intent.status in {DeliveryStatus.REST_ACCEPTED, DeliveryStatus.CONFIRMED}:
            if intent.exchange_order_id != exchange_order_id:
                raise EngineError("same client id acknowledged with a different exchange order id")
            return
        intent.attempts += 1
        intent.status = DeliveryStatus.REST_ACCEPTED
        intent.exchange_order_id = exchange_order_id
        intent.last_error = None
        managed = self.orders[intent.order.client_order_id]
        managed.lifecycle = OrderLifecycle.SUBMITTED
        managed.exchange_order_id = exchange_order_id

    def record_order_confirmation(self, intent_id: str, exchange_order_id: str) -> None:
        """Record a WebSocket/REST order state proving matching-engine acceptance."""
        intent = self.counter_intents[intent_id]
        if intent.exchange_order_id not in {None, exchange_order_id}:
            raise EngineError("order confirmation has a conflicting exchange order id")
        if intent.status in {DeliveryStatus.PENDING, DeliveryStatus.RETRYABLE}:
            intent.attempts += 1
        intent.status = DeliveryStatus.CONFIRMED
        intent.exchange_order_id = exchange_order_id
        intent.last_error = None
        managed = self.orders[intent.order.client_order_id]
        if managed.lifecycle not in {OrderLifecycle.PARTIALLY_FILLED, OrderLifecycle.FILLED}:
            managed.lifecycle = OrderLifecycle.RESTING
        managed.exchange_order_id = exchange_order_id

    def halt_for_liquidation(self, reason: str = "exchange liquidation event") -> None:
        self.halt(reason)

    def halt(self, reason: str) -> None:
        self.halted = True
        self.halt_reason = reason

    def cancellation_candidates(self) -> tuple[ManagedOrder, ...]:
        if not self.halted:
            return ()
        return tuple(
            order
            for order in self.orders.values()
            if order.remaining_quantity > 0
            and order.lifecycle
            in {
                OrderLifecycle.PLANNED,
                OrderLifecycle.RESTING,
                OrderLifecycle.PARTIALLY_FILLED,
            }
        )

    def snapshot(self) -> dict[str, Any]:
        """Return JSON-compatible durable state for restart recovery."""
        return {
            "net_position": str(self.net_position),
            "maker_filled_quantity": str(self.maker_filled_quantity),
            "taker_filled_quantity": str(self.taker_filled_quantity),
            "unknown_role_filled_quantity": str(self.unknown_role_filled_quantity),
            "paid_fees": str(self.paid_fees),
            "halted": self.halted,
            "halt_reason": self.halt_reason,
            "post_halt_executions": list(self.post_halt_executions),
            "processed_execution_ids": sorted(self.processed_execution_ids),
            "orders": [self._order_snapshot(order) for order in self.orders.values()],
            "counter_intents": [
                self._intent_snapshot(value) for value in self.counter_intents.values()
            ],
            "dust_buckets": [
                {
                    "key": key,
                    "side": value.side.value,
                    "price": str(value.price),
                    "quantity": str(value.quantity),
                    "execution_ids": list(value.execution_ids),
                }
                for key, value in self.dust_buckets.items()
            ],
        }

    @classmethod
    def restore(cls, plan: GridPlan, snapshot: dict[str, Any]) -> GridEngine:
        engine = cls(plan)
        engine.net_position = Decimal(snapshot["net_position"])
        engine.maker_filled_quantity = Decimal(snapshot.get("maker_filled_quantity", "0"))
        engine.taker_filled_quantity = Decimal(snapshot.get("taker_filled_quantity", "0"))
        engine.unknown_role_filled_quantity = Decimal(
            snapshot.get("unknown_role_filled_quantity", "0")
        )
        engine.paid_fees = Decimal(snapshot.get("paid_fees", "0"))
        engine.halted = bool(snapshot["halted"])
        engine.halt_reason = snapshot["halt_reason"]
        engine.post_halt_executions = list(snapshot["post_halt_executions"])
        engine.processed_execution_ids = set(snapshot["processed_execution_ids"])
        engine.orders = {}
        for raw in snapshot["orders"]:
            spec = cls._restore_order_spec(raw["spec"])
            engine.orders[spec.client_order_id] = ManagedOrder(
                spec=spec,
                filled_quantity=Decimal(raw["filled_quantity"]),
                lifecycle=OrderLifecycle(raw["lifecycle"]),
                exchange_order_id=raw["exchange_order_id"],
            )
        engine.counter_intents = {}
        for raw in snapshot["counter_intents"]:
            spec = cls._restore_order_spec(raw["order"])
            intent = CounterIntent(
                intent_id=raw["intent_id"],
                order=spec,
                source_execution_ids=tuple(raw["source_execution_ids"]),
                status=DeliveryStatus(raw["status"]),
                attempts=int(raw["attempts"]),
                last_error=raw["last_error"],
                exchange_order_id=raw["exchange_order_id"],
            )
            engine.counter_intents[intent.intent_id] = intent
        engine.dust_buckets = {
            raw["key"]: DustBucket(
                side=Side(raw["side"]),
                price=Decimal(raw["price"]),
                quantity=Decimal(raw["quantity"]),
                execution_ids=list(raw["execution_ids"]),
            )
            for raw in snapshot["dust_buckets"]
        }
        return engine

    @staticmethod
    def _order_snapshot(order: ManagedOrder) -> dict[str, Any]:
        return {
            "spec": GridEngine._spec_snapshot(order.spec),
            "filled_quantity": str(order.filled_quantity),
            "lifecycle": order.lifecycle.value,
            "exchange_order_id": order.exchange_order_id,
        }

    @staticmethod
    def _intent_snapshot(intent: CounterIntent) -> dict[str, Any]:
        return {
            "intent_id": intent.intent_id,
            "order": GridEngine._spec_snapshot(intent.order),
            "source_execution_ids": list(intent.source_execution_ids),
            "status": intent.status.value,
            "attempts": intent.attempts,
            "last_error": intent.last_error,
            "exchange_order_id": intent.exchange_order_id,
        }

    @staticmethod
    def _spec_snapshot(spec: OrderSpec) -> dict[str, Any]:
        return {
            "client_order_id": spec.client_order_id,
            "symbol": spec.symbol,
            "side": spec.side.value,
            "limit_price": str(spec.limit_price),
            "quantity": str(spec.quantity),
            "reduce_only": spec.reduce_only,
            "post_only": spec.post_only,
        }

    @staticmethod
    def _restore_order_spec(raw: dict[str, Any]) -> OrderSpec:
        return OrderSpec(
            client_order_id=raw["client_order_id"],
            symbol=raw["symbol"],
            side=Side(raw["side"]),
            limit_price=Decimal(raw["limit_price"]),
            quantity=Decimal(raw["quantity"]),
            reduce_only=bool(raw["reduce_only"]),
            post_only=bool(raw.get("post_only", True)),
        )
