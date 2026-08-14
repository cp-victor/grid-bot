from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from grid_bot.grid import GridConfig, GridConfigurationError, build_grid_plan
from grid_bot.models import InstrumentSpec, Side


def test_builds_buys_below_reference_and_sells_above(
    config: GridConfig, instrument: InstrumentSpec
) -> None:
    plan = build_grid_plan(config, instrument, Decimal("63000"))
    assert [(order.limit_price, order.side) for order in plan.orders] == [
        (Decimal("62000"), Side.BUY),
        (Decimal("62500"), Side.BUY),
        (Decimal("63500"), Side.SELL),
        (Decimal("64000"), Side.SELL),
    ]


def test_reference_between_levels_becomes_an_empty_pivot(
    config: GridConfig, instrument: InstrumentSpec
) -> None:
    plan = build_grid_plan(config, instrument, Decimal("63100"))

    assert plan.pivot_price == Decimal("63100")
    assert [(order.limit_price, order.side) for order in plan.orders] == [
        (Decimal("62100"), Side.BUY),
        (Decimal("62600"), Side.BUY),
        (Decimal("63600"), Side.SELL),
    ]
    assert all(order.limit_price != plan.pivot_price for order in plan.orders)


def test_reference_pivot_must_leave_one_level_on_each_side(
    config: GridConfig, instrument: InstrumentSpec
) -> None:
    with pytest.raises(GridConfigurationError, match="one grid level on each side"):
        build_grid_plan(config, instrument, Decimal("62200"))


def test_reference_pivot_must_follow_exchange_price_precision(
    config: GridConfig, instrument: InstrumentSpec
) -> None:
    with pytest.raises(GridConfigurationError, match="reference price"):
        build_grid_plan(config, instrument, Decimal("63000.5"))


def test_required_notional_is_exact_decimal(
    config: GridConfig, instrument: InstrumentSpec
) -> None:
    plan = build_grid_plan(config, instrument, Decimal("63000"))
    assert plan.required_initial_notional == Decimal("252")


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"upper_price": Decimal("62000")}, "lower price"),
        ({"spacing": Decimal(0)}, "spacing"),
        ({"quantity_per_level": Decimal("0.000001")}, "aligned"),
        ({"leverage": 51}, "leverage"),
        ({"margin_buffer_ratio": Decimal(1)}, "margin buffer"),
        ({"max_levels": 0}, "max_levels"),
    ],
)
def test_rejects_invalid_configuration_before_side_effects(
    config: GridConfig,
    instrument: InstrumentSpec,
    change: dict[str, object],
    message: str,
) -> None:
    with pytest.raises(GridConfigurationError, match=message):
        build_grid_plan(replace(config, **change), instrument, Decimal("63000"))


def test_rejects_reference_outside_range(
    config: GridConfig, instrument: InstrumentSpec
) -> None:
    with pytest.raises(GridConfigurationError, match="reference"):
        build_grid_plan(config, instrument, Decimal("65000"))


def test_rejects_order_below_extended_minimum_size(
    config: GridConfig, instrument: InstrumentSpec
) -> None:
    tiny_but_aligned = replace(config, quantity_per_level=Decimal("0.00001"))
    with pytest.raises(GridConfigurationError, match="below minimum"):
        build_grid_plan(tiny_but_aligned, instrument, Decimal("63000"))


def test_rejects_price_not_aligned_to_extended_tick(
    config: GridConfig, instrument: InstrumentSpec
) -> None:
    invalid = replace(config, spacing=Decimal("500.5"))
    with pytest.raises(GridConfigurationError, match="price step"):
        build_grid_plan(invalid, instrument, Decimal("63000"))


def test_initial_orders_are_post_only_and_not_reduce_only(
    config: GridConfig, instrument: InstrumentSpec
) -> None:
    plan = build_grid_plan(config, instrument, Decimal("63000"))
    assert all(order.post_only for order in plan.orders)
    assert all(not order.reduce_only for order in plan.orders)


def test_grid_level_cap_prevents_unbounded_work(
    config: GridConfig, instrument: InstrumentSpec
) -> None:
    excessive = replace(config, spacing=Decimal(1), max_levels=10)
    with pytest.raises(GridConfigurationError, match="maximum"):
        build_grid_plan(excessive, instrument, Decimal("63000"))


def test_extended_open_order_limit_is_enforced(
    config: GridConfig, instrument: InstrumentSpec
) -> None:
    limited_instrument = replace(instrument, max_open_orders=2)
    with pytest.raises(GridConfigurationError, match="exchange maximum"):
        build_grid_plan(config, limited_instrument, Decimal("63000"))
