from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

from grid_bot.engine import DeliveryStatus, Execution, GridEngine, OrderLifecycle
from grid_bot.extended import ExtendedAccountProjector, parse_account_message
from grid_bot.grid import GridPlan

FIXTURES = Path(__file__).parent / "fixtures"


def load(name: str) -> dict[str, object]:
    value = json.loads((FIXTURES / name).read_text())
    assert isinstance(value, dict)
    return value


def engine_with_rest_accepted_counter(plan: GridPlan) -> tuple[GridEngine, str]:
    engine = GridEngine(plan)
    initial = plan.orders[0]
    result = engine.process_execution(
        Execution(
            execution_id="seed-fill",
            client_order_id=initial.client_order_id,
            side=initial.side,
            price=initial.limit_price,
            quantity=Decimal("0.0002"),
            timestamp_ms=1,
        )
    )
    assert result.counter_intent_id is not None
    engine.record_rest_acceptance(result.counter_intent_id, "1791181340771614723")
    return engine, result.counter_intent_id


def test_websocket_new_confirms_rest_accepted_order(plan: GridPlan) -> None:
    engine, intent_id = engine_with_rest_accepted_counter(plan)
    raw = load("extended_order_message.json")
    order = raw["data"]["orders"][0]  # type: ignore[index]
    order["externalId"] = intent_id  # type: ignore[index]
    order["id"] = "1791181340771614723"  # type: ignore[index]
    order["status"] = "NEW"  # type: ignore[index]
    order["filledQty"] = "0"  # type: ignore[index]

    projector = ExtendedAccountProjector(engine)
    result = projector.apply(parse_account_message(raw))
    assert not result.orders_missing_trades
    assert engine.counter_intents[intent_id].status is DeliveryStatus.CONFIRMED
    assert engine.orders[intent_id].lifecycle is OrderLifecycle.RESTING


def test_cumulative_order_fill_ahead_of_local_state_requests_rest_reconciliation(
    plan: GridPlan,
) -> None:
    engine, intent_id = engine_with_rest_accepted_counter(plan)
    raw = load("extended_order_message.json")
    order = raw["data"]["orders"][0]  # type: ignore[index]
    order["externalId"] = intent_id  # type: ignore[index]
    order["id"] = "1791181340771614723"  # type: ignore[index]
    projector = ExtendedAccountProjector(engine)
    result = projector.apply(parse_account_message(raw))
    assert result.orders_missing_trades == (intent_id,)
    # ORDER filledQty is evidence of a gap, not a synthetic fill. Only a
    # unique TRADE row may mutate position and create a counter.
    assert engine.orders[intent_id].filled_quantity == 0


def test_trade_push_creates_counter_and_replayed_message_is_ignored(plan: GridPlan) -> None:
    engine = GridEngine(plan)
    initial = plan.orders[0]
    raw = load("extended_trade_message.json")
    trade = raw["data"]["trades"][0]  # type: ignore[index]
    trade["externalOrderId"] = initial.client_order_id  # type: ignore[index]
    trade["price"] = str(initial.limit_price)  # type: ignore[index]

    projector = ExtendedAccountProjector(engine)
    first = projector.apply(parse_account_message(raw))
    second = projector.apply(parse_account_message(raw))
    assert first.processed_trade_ids == ("1784963886257016832",)
    assert second.duplicate_or_stale_message
    assert engine.net_position == Decimal("0.00020")
    assert len(engine.counter_intents) == 1


def test_post_only_rejection_after_rest_ack_halts(plan: GridPlan) -> None:
    engine, intent_id = engine_with_rest_accepted_counter(plan)
    raw = load("extended_order_message.json")
    order = raw["data"]["orders"][0]  # type: ignore[index]
    order["externalId"] = intent_id  # type: ignore[index]
    order["status"] = "REJECTED"  # type: ignore[index]
    order["statusReason"] = "POST_ONLY_FAILED"  # type: ignore[index]
    order["filledQty"] = "0"  # type: ignore[index]

    ExtendedAccountProjector(engine).apply(parse_account_message(raw))
    assert engine.halted
    assert engine.counter_intents[intent_id].status is DeliveryStatus.CANCELED
    assert "POST_ONLY_FAILED" in (engine.halt_reason or "")
