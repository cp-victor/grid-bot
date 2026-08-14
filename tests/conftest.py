from __future__ import annotations

from decimal import Decimal

import pytest

from grid_bot.grid import GridConfig, GridPlan, build_grid_plan
from grid_bot.models import InstrumentSpec


@pytest.fixture
def instrument() -> InstrumentSpec:
    return InstrumentSpec(
        symbol="BTC-USD",
        size_decimals=5,
        max_leverage=50,
        minimum_order_size=Decimal("0.0001"),
        size_step=Decimal("0.00001"),
        price_step=Decimal("1"),
        max_open_orders=200,
    )


@pytest.fixture
def config() -> GridConfig:
    return GridConfig(
        symbol="BTC-USD",
        lower_price=Decimal("62000"),
        upper_price=Decimal("64000"),
        spacing=Decimal("500"),
        quantity_per_level=Decimal("0.001"),
        leverage=5,
        margin_buffer_ratio=Decimal("0.20"),
    )


@pytest.fixture
def plan(config: GridConfig, instrument: InstrumentSpec) -> GridPlan:
    return build_grid_plan(config, instrument, Decimal("63000"))
