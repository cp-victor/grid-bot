from __future__ import annotations

import json
import random
from dataclasses import replace
from decimal import Decimal

import pytest

from grid_bot.engine import (
    DeliveryStatus,
    EngineError,
    Execution,
    FillDisposition,
    GridEngine,
    InvalidExecutionError,
    UnknownOrderError,
)
from grid_bot.grid import GridConfig, GridPlan, build_grid_plan
from grid_bot.models import LiquidityRole, Side


def execution(
    plan: GridPlan,
    execution_id: str,
    quantity: str,
    *,
    order_index: int = 0,
    side: Side | None = None,
) -> Execution:
    order = plan.orders[order_index]
    return Execution(
        execution_id=execution_id,
        client_order_id=order.client_order_id,
        side=side or order.side,
        price=order.limit_price,
        quantity=Decimal(quantity),
        timestamp_ms=1_786_663_207_514,
    )


def test_partial_fill_creates_counter_for_exact_base_quantity(plan: GridPlan) -> None:
    engine = GridEngine(plan)
    result = engine.process_execution(execution(plan, "fill-1", "0.0002"))
    assert result.disposition is FillDisposition.COUNTER_CREATED
    intent = engine.counter_intents[result.counter_intent_id or ""]
    assert intent.order.side is Side.SELL
    assert intent.order.quantity == Decimal("0.0002")
    assert intent.order.limit_price == Decimal("62500")
    assert intent.order.post_only
    assert not intent.order.reduce_only
    assert engine.net_position == Decimal("0.0002")


def test_duplicate_fill_is_ignored_without_duplicate_counter(plan: GridPlan) -> None:
    engine = GridEngine(plan)
    event = execution(plan, "fill-1", "0.0002")
    first = engine.process_execution(event)
    second = engine.process_execution(event)
    assert first.disposition is FillDisposition.COUNTER_CREATED
    assert second.disposition is FillDisposition.DUPLICATE_IGNORED
    assert len(engine.counter_intents) == 1
    assert engine.net_position == Decimal("0.0002")


def test_multiple_partial_fills_counter_only_each_new_delta(plan: GridPlan) -> None:
    engine = GridEngine(plan)
    for event in (
        execution(plan, "fill-1", "0.0002"),
        execution(plan, "fill-2", "0.0003"),
        execution(plan, "fill-2", "0.0003"),  # replay
        execution(plan, "fill-3", "0.0005"),
    ):
        engine.process_execution(event)

    assert sum(
        (intent.order.quantity for intent in engine.counter_intents.values()), Decimal(0)
    ) == Decimal("0.001")
    assert engine.net_position == Decimal("0.001")


def test_out_of_order_unique_fills_are_all_accounted_once(plan: GridPlan) -> None:
    engine = GridEngine(plan)
    events = [
        execution(plan, "fill-3", "0.0005"),
        execution(plan, "fill-1", "0.0002"),
        execution(plan, "fill-2", "0.0003"),
    ]
    for event in events:
        engine.process_execution(event)
    assert engine.net_position == Decimal("0.001")
    assert sum(
        (intent.order.quantity for intent in engine.counter_intents.values()), Decimal(0)
    ) == Decimal("0.001")


def test_overfill_is_rejected_atomically(plan: GridPlan) -> None:
    engine = GridEngine(plan)
    with pytest.raises(InvalidExecutionError, match="exceeds remaining"):
        engine.process_execution(execution(plan, "bad", "0.00101"))
    assert engine.net_position == 0
    assert not engine.processed_execution_ids
    assert not engine.counter_intents


def test_invalid_counter_price_is_rejected_before_any_state_mutation(
    plan: GridPlan,
) -> None:
    sell_index = next(
        index for index, order in enumerate(plan.orders) if order.side is Side.SELL
    )
    malformed_plan = replace(
        plan,
        config=replace(plan.config, spacing=Decimal("70000")),
    )
    engine = GridEngine(malformed_plan)
    event = replace(
        execution(malformed_plan, "bad-counter", "0.0002", order_index=sell_index),
        liquidity_role=LiquidityRole.TAKER,
        fee=Decimal("1.25"),
    )

    with pytest.raises(InvalidExecutionError, match="counter price"):
        engine.process_execution(event)

    managed = engine.orders[event.client_order_id]
    assert managed.filled_quantity == 0
    assert managed.lifecycle.value == "planned"
    assert engine.net_position == 0
    assert engine.taker_filled_quantity == 0
    assert engine.paid_fees == 0
    assert not engine.processed_execution_ids
    assert not engine.counter_intents
    assert not engine.dust_buckets


@pytest.mark.parametrize("quantity", ["0", "-0.001", "0.000001"])
def test_invalid_fill_quantity_is_rejected(plan: GridPlan, quantity: str) -> None:
    engine = GridEngine(plan)
    with pytest.raises(InvalidExecutionError):
        engine.process_execution(execution(plan, "bad", quantity))


def test_wrong_side_and_unknown_order_are_rejected(plan: GridPlan) -> None:
    engine = GridEngine(plan)
    with pytest.raises(InvalidExecutionError, match="side"):
        engine.process_execution(execution(plan, "bad-side", "0.0002", side=Side.SELL))
    unknown = replace(execution(plan, "unknown", "0.0002"), client_order_id="missing")
    with pytest.raises(UnknownOrderError):
        engine.process_execution(unknown)


def test_tiny_fills_accumulate_until_counter_is_tradeable(plan: GridPlan) -> None:
    engine = GridEngine(plan)
    # Extended BTC-USD currently requires at least 0.0001 BTC per order.
    first = engine.process_execution(execution(plan, "fill-1", "0.00005"))
    second = engine.process_execution(execution(plan, "fill-2", "0.00005"))
    assert first.disposition is FillDisposition.DUST_ACCUMULATED
    assert second.disposition is FillDisposition.COUNTER_CREATED
    intent = engine.counter_intents[second.counter_intent_id or ""]
    assert intent.order.quantity == Decimal("0.00010")
    assert intent.source_execution_ids == ("fill-1", "fill-2")


def test_retry_reuses_same_client_order_id(plan: GridPlan) -> None:
    engine = GridEngine(plan)
    result = engine.process_execution(execution(plan, "fill-1", "0.0002"))
    intent_id = result.counter_intent_id or ""
    original_client_id = engine.counter_intents[intent_id].order.client_order_id
    engine.record_submission_failure(intent_id, "timeout: outcome unknown")
    candidate = engine.submission_candidates()[0]
    assert candidate.status is DeliveryStatus.RETRYABLE
    assert candidate.order.client_order_id == original_client_id
    assert candidate.attempts == 1


def test_duplicate_rest_ack_is_idempotent_but_conflicting_ack_is_not(plan: GridPlan) -> None:
    engine = GridEngine(plan)
    result = engine.process_execution(execution(plan, "fill-1", "0.0002"))
    intent_id = result.counter_intent_id or ""
    engine.record_rest_acceptance(intent_id, "exchange-123")
    engine.record_rest_acceptance(intent_id, "exchange-123")
    assert engine.counter_intents[intent_id].status is DeliveryStatus.REST_ACCEPTED
    with pytest.raises(EngineError, match="different exchange order"):
        engine.record_rest_acceptance(intent_id, "exchange-456")


def test_counter_fill_creates_reverse_order_at_previous_level(plan: GridPlan) -> None:
    engine = GridEngine(plan)
    first = engine.process_execution(execution(plan, "buy-fill", "0.0002"))
    sell_order = engine.counter_intents[first.counter_intent_id or ""].order
    sell_fill = Execution(
        execution_id="sell-fill",
        client_order_id=sell_order.client_order_id,
        side=Side.SELL,
        price=sell_order.limit_price,
        quantity=sell_order.quantity,
        timestamp_ms=1_786_663_208_000,
    )
    second = engine.process_execution(sell_fill)
    buy_order = engine.counter_intents[second.counter_intent_id or ""].order
    assert buy_order.side is Side.BUY
    assert buy_order.quantity == Decimal("0.0002")
    assert buy_order.limit_price == Decimal("62000")
    assert engine.net_position == 0


@pytest.mark.parametrize(
    ("filled_side", "filled_price", "counter_side"),
    [
        (Side.BUY, Decimal("63336.4"), Side.SELL),
        (Side.SELL, Decimal("63386.4"), Side.BUY),
    ],
)
def test_first_fill_from_either_side_uses_vacant_reference_pivot(
    instrument,
    filled_side: Side,
    filled_price: Decimal,
    counter_side: Side,
) -> None:
    pivot_instrument = replace(instrument, price_step=Decimal("0.1"))
    config = GridConfig(
        symbol="BTC-USD",
        lower_price=Decimal("63000"),
        upper_price=Decimal("63700"),
        spacing=Decimal("25"),
        quantity_per_level=Decimal("0.00010"),
        leverage=2,
    )
    plan = build_grid_plan(config, pivot_instrument, Decimal("63361.4"))
    engine = GridEngine(plan)
    filled_order = next(
        order
        for order in plan.orders
        if order.side is filled_side and order.limit_price == filled_price
    )

    result = engine.process_execution(
        Execution(
            execution_id=f"first-{filled_side.value}",
            client_order_id=filled_order.client_order_id,
            side=filled_side,
            price=filled_price,
            quantity=filled_order.quantity,
            timestamp_ms=1_786_663_208_000,
        )
    )

    counter = engine.counter_intents[result.counter_intent_id or ""].order
    assert plan.pivot_price == Decimal("63361.4")
    assert counter.side is counter_side
    assert counter.limit_price == plan.pivot_price
    assert sum(
        order.spec.limit_price == plan.pivot_price for order in engine.orders.values()
    ) == 1


def test_restart_preserves_deduplication_outbox_and_decimal_values(plan: GridPlan) -> None:
    engine = GridEngine(plan)
    event = execution(plan, "fill-1", "0.0002")
    engine.process_execution(event)
    serialized = json.loads(json.dumps(engine.snapshot()))
    recovered = GridEngine.restore(plan, serialized)
    result = recovered.process_execution(event)
    assert result.disposition is FillDisposition.DUPLICATE_IGNORED
    assert recovered.net_position == Decimal("0.0002")
    assert len(recovered.counter_intents) == 1


def test_liquidation_halts_new_counter_creation_and_requests_cancellation(
    plan: GridPlan,
) -> None:
    engine = GridEngine(plan)
    engine.halt_for_liquidation()
    result = engine.process_execution(execution(plan, "racing-fill", "0.0002"))
    assert result.disposition is FillDisposition.HALTED_FILL_RECORDED
    assert engine.net_position == Decimal("0.0002")
    assert not engine.counter_intents
    assert engine.post_halt_executions == ["racing-fill"]
    assert engine.cancellation_candidates()


def test_counter_quantity_invariant_holds_for_replays_and_random_order(plan: GridPlan) -> None:
    unique = [
        execution(plan, f"fill-{index}", "0.00001")
        for index in range(1, 101)
    ]
    delivered = unique + unique[::3] + unique[::7]
    random.Random(42).shuffle(delivered)
    engine = GridEngine(plan)
    for event in delivered:
        engine.process_execution(event)

    counter_quantity = sum(
        (intent.order.quantity for intent in engine.counter_intents.values()), Decimal(0)
    )
    dust_quantity = sum(
        (bucket.quantity for bucket in engine.dust_buckets.values()), Decimal(0)
    )
    assert counter_quantity + dust_quantity == Decimal("0.00100")
    assert engine.net_position == Decimal("0.00100")


def test_extended_client_order_ids_are_numeric_and_stable(plan: GridPlan) -> None:
    first = plan.orders[0].client_order_id
    assert first.isdecimal()
    assert first == plan.orders[0].client_order_id
    assert 0 < int(first) < 2**63
    assert len(first) <= 19


def test_maker_taker_role_changes_metrics_not_counter_quantity(plan: GridPlan) -> None:
    engine = GridEngine(plan)
    maker = replace(
        execution(plan, "maker-fill", "0.0002"),
        liquidity_role=LiquidityRole.MAKER,
        fee=Decimal("0"),
    )
    taker = replace(
        execution(plan, "taker-fill", "0.0003"),
        liquidity_role=LiquidityRole.TAKER,
        fee=Decimal("0.00475"),
    )
    engine.process_execution(maker)
    engine.process_execution(taker)
    assert engine.maker_filled_quantity == Decimal("0.0002")
    assert engine.taker_filled_quantity == Decimal("0.0003")
    assert engine.paid_fees == Decimal("0.00475")
    assert sum(
        (intent.order.quantity for intent in engine.counter_intents.values()), Decimal(0)
    ) == Decimal("0.0005")
