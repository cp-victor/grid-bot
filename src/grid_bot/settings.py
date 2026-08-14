from __future__ import annotations

from decimal import Decimal
from enum import StrEnum
from typing import Self

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator


class ExtendedNetwork(StrEnum):
    TESTNET = "testnet"
    MAINNET = "mainnet"


class ExecutionMode(StrEnum):
    PAPER = "paper"
    LIVE_TESTNET = "live_testnet"


class SizingMode(StrEnum):
    FIXED_BASE = "fixed_base"
    FIXED_NOTIONAL = "fixed_notional"


class BotSettings(BaseModel):
    """User-controlled strategy and safety settings exposed by the dashboard."""

    model_config = ConfigDict(extra="forbid")

    # Paper trading benefits from the liquid, non-zero public market data on
    # mainnet. Signed execution remains independently restricted to testnet.
    network: ExtendedNetwork = ExtendedNetwork.MAINNET
    execution_mode: ExecutionMode = ExecutionMode.PAPER
    market: str = "BTC-USD"
    lower_price: Decimal = Decimal("62000")
    upper_price: Decimal = Decimal("65000")
    spacing: Decimal = Decimal("25")
    sizing_mode: SizingMode = SizingMode.FIXED_BASE
    quantity_per_level: Decimal = Decimal("0.00010")
    notional_per_level: Decimal = Decimal("10")
    leverage: int = Field(default=2, ge=1, le=100)
    margin_buffer_ratio: Decimal = Decimal("0.20")
    paper_equity: Decimal = Decimal("1000")

    # Hard local guards. Exchange risk checks still remain authoritative.
    max_gross_notional: Decimal = Decimal("1000")
    max_abs_position: Decimal = Decimal("0.005")
    max_session_loss: Decimal = Field(
        default=Decimal("50"),
        validation_alias=AliasChoices("max_session_loss", "max_daily_loss"),
    )
    max_abs_hourly_funding_rate: Decimal = Decimal("0.005")
    stale_market_seconds: float = Field(default=10.0, ge=1.0, le=300.0)
    max_market_data_recoveries_per_hour: int = Field(default=3, ge=0, le=60)

    # Grid orders never use slippage: they are post-only. This is reserved for
    # a future reduce-only emergency close, where Extended still requires a price.
    emergency_slippage_bps: int = Field(default=150, ge=0, le=500)
    maker_fee_rate: Decimal = Decimal("0")
    taker_fee_rate: Decimal = Decimal("0.00025")

    rest_poll_interval_seconds: float = Field(default=1.0, ge=0.25, le=30.0)
    metadata_poll_interval_seconds: float = Field(default=10.0, ge=2.0, le=300.0)
    reconnect_max_seconds: float = Field(default=30.0, ge=1.0, le=300.0)
    auto_start_paper: bool = False

    @model_validator(mode="after")
    def validate_strategy(self) -> Self:
        if (
            self.execution_mode is ExecutionMode.LIVE_TESTNET
            and self.network is not ExtendedNetwork.TESTNET
        ):
            raise ValueError("live execution is restricted to Extended testnet")
        if self.lower_price <= 0 or self.lower_price >= self.upper_price:
            raise ValueError("lower_price must be positive and below upper_price")
        if self.spacing <= 0:
            raise ValueError("spacing must be positive")
        if self.quantity_per_level <= 0 or self.notional_per_level <= 0:
            raise ValueError("sizing values must be positive")
        if not Decimal(0) <= self.margin_buffer_ratio < Decimal(1):
            raise ValueError("margin_buffer_ratio must be in [0, 1)")
        for name, value in (
            ("paper_equity", self.paper_equity),
            ("max_gross_notional", self.max_gross_notional),
            ("max_abs_position", self.max_abs_position),
            ("max_session_loss", self.max_session_loss),
            ("max_abs_hourly_funding_rate", self.max_abs_hourly_funding_rate),
        ):
            if value <= 0:
                raise ValueError(f"{name} must be positive")
        if self.maker_fee_rate < 0 or self.taker_fee_rate < 0:
            raise ValueError("fee rates cannot be negative")
        return self
