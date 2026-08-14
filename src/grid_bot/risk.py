from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from grid_bot.grid import GridPlan


class RiskCheckError(RuntimeError):
    """Raised when a strategy must not place its initial orders."""


@dataclass(frozen=True, slots=True)
class AccountRiskSnapshot:
    equity: Decimal
    unsettled_funding: Decimal
    # Extended positions are signed: long positive, short negative.
    position_value: Decimal
    open_buy_order_notional: Decimal
    open_sell_order_notional: Decimal
    other_markets_initial_margin: Decimal
    exchange_allowed_leverage: int
    maintenance_margin_required: Decimal

    @property
    def effective_equity(self) -> Decimal:
        return self.equity + self.unsettled_funding

    @property
    def is_liquidatable(self) -> bool:
        return self.effective_equity <= self.maintenance_margin_required


@dataclass(frozen=True, slots=True)
class BuyingPowerAssessment:
    effective_leverage: int
    effective_equity: Decimal
    usable_equity_after_buffer: Decimal
    projected_long_exposure: Decimal
    projected_short_exposure: Decimal
    required_market_exposure: Decimal
    required_market_initial_margin: Decimal
    total_initial_margin: Decimal
    available_margin_after_grid: Decimal


def assess_initial_buying_power(
    plan: GridPlan,
    account: AccountRiskSnapshot,
) -> BuyingPowerAssessment:
    equity = account.effective_equity
    if equity <= 0:
        raise RiskCheckError("account equity is not positive after funding")
    if account.is_liquidatable:
        raise RiskCheckError("account is at or below maintenance margin")
    if plan.config.leverage > account.exchange_allowed_leverage:
        raise RiskCheckError(
            f"strategy leverage {plan.config.leverage} exceeds account allowance "
            f"{account.exchange_allowed_leverage}"
        )

    usable_equity = equity * (Decimal(1) - plan.config.margin_buffer_ratio)
    projected_long = abs(
        account.position_value + account.open_buy_order_notional + plan.buy_notional
    )
    projected_short = abs(
        account.position_value - account.open_sell_order_notional - plan.sell_notional
    )
    required_exposure = max(projected_long, projected_short)
    required_market_margin = required_exposure / Decimal(plan.config.leverage)
    total_initial_margin = account.other_markets_initial_margin + required_market_margin
    available_margin = usable_equity - total_initial_margin
    if available_margin < 0:
        raise RiskCheckError(
            "insufficient margin after Extended worst-side calculation: "
            f"required {total_initial_margin}, usable equity {usable_equity}"
        )

    return BuyingPowerAssessment(
        effective_leverage=plan.config.leverage,
        effective_equity=equity,
        usable_equity_after_buffer=usable_equity,
        projected_long_exposure=projected_long,
        projected_short_exposure=projected_short,
        required_market_exposure=required_exposure,
        required_market_initial_margin=required_market_margin,
        total_initial_margin=total_initial_margin,
        available_margin_after_grid=available_margin,
    )
