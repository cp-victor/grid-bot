from __future__ import annotations

from collections import deque
from decimal import Decimal

from grid_bot.engine import DeliveryStatus, Execution, GridEngine, OrderLifecycle
from grid_bot.exchange import (
    AmbiguousPlacementError,
    CounterOrderDispatcher,
    DefinitivePlacementError,
    PlacementAcknowledgement,
    ReconciliationUnavailable,
    RemoteOrder,
    RemoteOrderStatus,
)
from grid_bot.grid import GridPlan
from grid_bot.models import OrderSpec, Side


class ScriptedExchange:
    def __init__(self) -> None:
        self.placement_results: deque[object] = deque()
        self.reconciliation_results: deque[object] = deque()
        self.placed_orders: list[OrderSpec] = []
        self.reconciled_client_ids: list[str] = []

    def place_order(self, order: OrderSpec) -> PlacementAcknowledgement:
        self.placed_orders.append(order)
        result = self.placement_results.popleft()
        if isinstance(result, Exception):
            raise result
        assert isinstance(result, PlacementAcknowledgement)
        return result

    def find_order_by_client_id(self, client_order_id: str) -> RemoteOrder | None:
        self.reconciled_client_ids.append(client_order_id)
        result = self.reconciliation_results.popleft()
        if isinstance(result, Exception):
            raise result
        assert result is None or isinstance(result, RemoteOrder)
        return result


def engine_with_counter(plan: GridPlan) -> tuple[GridEngine, str]:
    engine = GridEngine(plan)
    initial = max(
        (order for order in plan.orders if order.side is Side.BUY),
        key=lambda order: order.limit_price,
    )
    result = engine.process_execution(
        Execution(
            execution_id="fill-1",
            client_order_id=initial.client_order_id,
            side=initial.side,
            price=initial.limit_price,
            quantity=Decimal("0.0002"),
            timestamp_ms=1,
        )
    )
    assert result.counter_intent_id is not None
    return engine, result.counter_intent_id


def test_counter_waits_for_own_crossing_order_before_dispatch(plan: GridPlan) -> None:
    engine = GridEngine(plan)
    buys = sorted(
        (order for order in plan.orders if order.side is Side.BUY),
        key=lambda order: order.limit_price,
        reverse=True,
    )
    nearer_buy, farther_buy = buys[:2]
    result = engine.process_execution(
        Execution(
            execution_id="farther-fill",
            client_order_id=farther_buy.client_order_id,
            side=farther_buy.side,
            price=farther_buy.limit_price,
            quantity=farther_buy.quantity,
            timestamp_ms=1,
        )
    )
    intent_id = result.counter_intent_id or ""
    exchange = ScriptedExchange()
    dispatcher = CounterOrderDispatcher(engine, exchange)

    dispatcher.dispatch(intent_id)

    intent = engine.counter_intents[intent_id]
    assert intent.order.side is Side.SELL
    assert intent.order.limit_price == nearer_buy.limit_price
    assert intent.order.quantity == farther_buy.quantity
    assert intent.status is DeliveryStatus.DEFERRED
    assert not exchange.placed_orders

    blocker = engine.orders[nearer_buy.client_order_id]
    blocker.lifecycle = OrderLifecycle.CANCELED
    exchange.placement_results.append(PlacementAcknowledgement("oid-after-blocker"))
    dispatcher.dispatch(intent_id)

    assert intent.status is DeliveryStatus.REST_ACCEPTED
    assert exchange.placed_orders == [intent.order]


def test_rest_acceptance_is_not_yet_matching_engine_confirmation(plan: GridPlan) -> None:
    engine, intent_id = engine_with_counter(plan)
    exchange = ScriptedExchange()
    exchange.placement_results.append(PlacementAcknowledgement("oid-1"))
    CounterOrderDispatcher(engine, exchange).dispatch(intent_id)
    intent = engine.counter_intents[intent_id]
    assert intent.status is DeliveryStatus.REST_ACCEPTED
    assert intent.exchange_order_id == "oid-1"
    assert len(exchange.placed_orders) == 1

    engine.record_order_confirmation(intent_id, "oid-1")
    assert intent.status is DeliveryStatus.CONFIRMED


def test_timeout_after_acceptance_reconciles_without_second_order(plan: GridPlan) -> None:
    engine, intent_id = engine_with_counter(plan)
    exchange = ScriptedExchange()
    exchange.placement_results.append(AmbiguousPlacementError("HTTP timeout"))
    dispatcher = CounterOrderDispatcher(engine, exchange)
    dispatcher.dispatch(intent_id)

    client_id = engine.counter_intents[intent_id].order.client_order_id
    exchange.reconciliation_results.append(
        RemoteOrder(client_id, "oid-accepted", RemoteOrderStatus.OPEN)
    )
    dispatcher.dispatch(intent_id)

    assert engine.counter_intents[intent_id].status is DeliveryStatus.CONFIRMED
    assert len(exchange.placed_orders) == 1
    assert exchange.reconciled_client_ids == [client_id]


def test_timeout_before_acceptance_retries_only_after_proven_missing(plan: GridPlan) -> None:
    engine, intent_id = engine_with_counter(plan)
    exchange = ScriptedExchange()
    exchange.placement_results.extend(
        [
            AmbiguousPlacementError("connection reset before response"),
            PlacementAcknowledgement("oid-retry"),
        ]
    )
    dispatcher = CounterOrderDispatcher(engine, exchange)
    dispatcher.dispatch(intent_id)
    exchange.reconciliation_results.append(None)
    dispatcher.dispatch(intent_id)

    assert engine.counter_intents[intent_id].status is DeliveryStatus.REST_ACCEPTED
    assert len(exchange.placed_orders) == 2
    assert exchange.placed_orders[0].client_order_id == exchange.placed_orders[1].client_order_id


def test_reconciliation_outage_prefers_no_retry_over_duplicate_order(plan: GridPlan) -> None:
    engine, intent_id = engine_with_counter(plan)
    exchange = ScriptedExchange()
    exchange.placement_results.append(AmbiguousPlacementError("timeout"))
    dispatcher = CounterOrderDispatcher(engine, exchange)
    dispatcher.dispatch(intent_id)
    exchange.reconciliation_results.append(ReconciliationUnavailable("info API down"))
    dispatcher.dispatch(intent_id)

    assert engine.counter_intents[intent_id].status is DeliveryStatus.RETRYABLE
    assert len(exchange.placed_orders) == 1
    assert not engine.halted


def test_definitive_counter_rejection_halts_strategy(plan: GridPlan) -> None:
    engine, intent_id = engine_with_counter(plan)
    exchange = ScriptedExchange()
    exchange.placement_results.append(DefinitivePlacementError("NOT_ENOUGH_FUNDS"))
    CounterOrderDispatcher(engine, exchange).dispatch(intent_id)

    intent = engine.counter_intents[intent_id]
    assert intent.status is DeliveryStatus.BLOCKED
    assert engine.halted
    assert "NOT_ENOUGH_FUNDS" in (engine.halt_reason or "")


def test_remote_terminal_status_blocks_retry_and_halts(plan: GridPlan) -> None:
    engine, intent_id = engine_with_counter(plan)
    exchange = ScriptedExchange()
    exchange.placement_results.append(AmbiguousPlacementError("timeout"))
    dispatcher = CounterOrderDispatcher(engine, exchange)
    dispatcher.dispatch(intent_id)
    client_id = engine.counter_intents[intent_id].order.client_order_id
    exchange.reconciliation_results.append(
        RemoteOrder(client_id, "oid-rejected", RemoteOrderStatus.REJECTED)
    )
    dispatcher.dispatch(intent_id)

    assert engine.counter_intents[intent_id].status is DeliveryStatus.BLOCKED
    assert engine.halted
    assert len(exchange.placed_orders) == 1


def test_matching_engine_can_reject_after_rest_api_accepted(plan: GridPlan) -> None:
    engine, intent_id = engine_with_counter(plan)
    exchange = ScriptedExchange()
    exchange.placement_results.append(PlacementAcknowledgement("oid-1"))
    CounterOrderDispatcher(engine, exchange).dispatch(intent_id)
    assert engine.counter_intents[intent_id].status is DeliveryStatus.REST_ACCEPTED

    engine.record_submission_rejection(intent_id, "POST_ONLY_FAILED")
    assert engine.counter_intents[intent_id].status is DeliveryStatus.BLOCKED
    assert engine.halted
