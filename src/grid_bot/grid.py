from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from grid_bot.models import (
    InstrumentSpec,
    OrderSpec,
    Side,
    deterministic_client_order_id,
)


class GridConfigurationError(ValueError):
    """Raised before any exchange side effect when grid input is unsafe."""


@dataclass(frozen=True, slots=True)
class GridConfig:
    symbol: str
    lower_price: Decimal
    upper_price: Decimal
    spacing: Decimal
    quantity_per_level: Decimal
    leverage: int
    margin_buffer_ratio: Decimal = Decimal("0.20")
    max_levels: int = 500


@dataclass(frozen=True, slots=True)
class GridPlan:
    config: GridConfig
    instrument: InstrumentSpec
    reference_price: Decimal
    pivot_price: Decimal
    orders: tuple[OrderSpec, ...]

    @property
    def required_initial_notional(self) -> Decimal:
        """Conservative gross sum; use risk.projected_market_exposure for Extended margin."""
        return sum((order.notional for order in self.orders), start=Decimal(0))

    @property
    def buy_notional(self) -> Decimal:
        return sum(
            (order.notional for order in self.orders if order.side is Side.BUY),
            start=Decimal(0),
        )

    @property
    def sell_notional(self) -> Decimal:
        return sum(
            (order.notional for order in self.orders if order.side is Side.SELL),
            start=Decimal(0),
        )


def build_grid_plan(
    config: GridConfig,
    instrument: InstrumentSpec,
    reference_price: Decimal,
) -> GridPlan:
    _validate(config, instrument, reference_price)

    # The current reference is an intentionally vacant pivot. Anchoring every
    # level to it guarantees that the nearest filled order creates its first
    # counter in that vacant slot instead of colliding with an initial order.
    levels: list[tuple[Decimal, Side]] = []

    level = reference_price - config.spacing
    while level >= config.lower_price:
        levels.append((level, Side.BUY))
        _validate_level_count(config, levels)
        level -= config.spacing

    level = reference_price + config.spacing
    while level <= config.upper_price:
        levels.append((level, Side.SELL))
        _validate_level_count(config, levels)
        level += config.spacing

    if not any(side is Side.BUY for _, side in levels) or not any(
        side is Side.SELL for _, side in levels
    ):
        raise GridConfigurationError(
            "reference pivot must leave at least one grid level on each side"
        )
    if len(levels) > instrument.max_open_orders:
        raise GridConfigurationError(
            f"grid exceeds exchange maximum of {instrument.max_open_orders} open orders"
        )

    orders = tuple(
        OrderSpec(
            client_order_id=deterministic_client_order_id(
                f"initial:{config.symbol}:{side}:{level}:{index}"
            ),
            symbol=config.symbol,
            side=side,
            limit_price=level,
            quantity=config.quantity_per_level,
        )
        for index, (level, side) in enumerate(sorted(levels, key=lambda item: item[0]))
    )
    return GridPlan(config, instrument, reference_price, reference_price, orders)


def _validate_level_count(
    config: GridConfig,
    levels: list[tuple[Decimal, Side]],
) -> None:
    if len(levels) > config.max_levels:
        raise GridConfigurationError(
            f"grid exceeds configured maximum of {config.max_levels} levels"
        )


def _validate(
    config: GridConfig,
    instrument: InstrumentSpec,
    reference_price: Decimal,
) -> None:
    if config.symbol != instrument.symbol:
        raise GridConfigurationError("config and instrument symbols differ")
    if config.lower_price <= 0 or config.lower_price >= config.upper_price:
        raise GridConfigurationError("lower price must be positive and below upper price")
    if config.spacing <= 0:
        raise GridConfigurationError("spacing must be positive")
    if not instrument.is_size_aligned(config.quantity_per_level):
        raise GridConfigurationError(
            f"quantity must be positive and aligned to {instrument.size_decimals} decimals"
        )
    if config.quantity_per_level < instrument.minimum_order_size:
        raise GridConfigurationError(
            f"quantity {config.quantity_per_level} is below minimum order size "
            f"{instrument.minimum_order_size}"
        )
    for name, value in (
        ("lower price", config.lower_price),
        ("upper price", config.upper_price),
        ("spacing", config.spacing),
    ):
        if not instrument.is_price_aligned(value):
            raise GridConfigurationError(
                f"{name} must be aligned to price step {instrument.price_step}"
            )
    if not config.lower_price <= reference_price <= config.upper_price:
        raise GridConfigurationError("reference price must be inside configured range")
    if not instrument.is_price_aligned(reference_price):
        raise GridConfigurationError(
            f"reference price must be aligned to price step {instrument.price_step}"
        )
    if config.leverage <= 0 or config.leverage > instrument.max_leverage:
        raise GridConfigurationError(
            f"leverage {config.leverage} exceeds instrument maximum {instrument.max_leverage}"
        )
    if not Decimal(0) <= config.margin_buffer_ratio < Decimal(1):
        raise GridConfigurationError("margin buffer must be in [0, 1)")
    if config.max_levels <= 0:
        raise GridConfigurationError("max_levels must be positive")
