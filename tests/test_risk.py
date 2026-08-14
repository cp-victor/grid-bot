from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from grid_bot.grid import GridPlan
from grid_bot.risk import AccountRiskSnapshot, RiskCheckError, assess_initial_buying_power


@pytest.fixture
def account() -> AccountRiskSnapshot:
    return AccountRiskSnapshot(
        equity=Decimal("100"),
        unsettled_funding=Decimal(0),
        position_value=Decimal("20"),
        open_buy_order_notional=Decimal("10"),
        open_sell_order_notional=Decimal("15"),
        other_markets_initial_margin=Decimal("10"),
        exchange_allowed_leverage=10,
        maintenance_margin_required=Decimal("10"),
    )


def test_uses_extended_worst_side_margin_formula(
    plan: GridPlan, account: AccountRiskSnapshot
) -> None:
    result = assess_initial_buying_power(plan, account)
    assert result.usable_equity_after_buffer == Decimal("80.00")
    assert result.projected_long_exposure == Decimal("154.500")
    assert result.projected_short_exposure == Decimal("122.500")
    assert result.required_market_exposure == Decimal("154.500")
    assert result.required_market_initial_margin == Decimal("30.900")
    assert result.total_initial_margin == Decimal("40.900")
    assert result.available_margin_after_grid == Decimal("39.100")


def test_neutral_grid_uses_larger_side_not_gross_sum(plan: GridPlan) -> None:
    neutral = AccountRiskSnapshot(
        equity=Decimal("100"),
        unsettled_funding=Decimal(0),
        position_value=Decimal(0),
        open_buy_order_notional=Decimal(0),
        open_sell_order_notional=Decimal(0),
        other_markets_initial_margin=Decimal(0),
        exchange_allowed_leverage=10,
        maintenance_margin_required=Decimal("1"),
    )
    result = assess_initial_buying_power(plan, neutral)
    assert plan.required_initial_notional == Decimal("252")
    assert result.required_market_exposure == Decimal("127.500")


def test_exact_buying_power_is_accepted(plan: GridPlan, account: AccountRiskSnapshot) -> None:
    exact = replace(account, equity=Decimal("51.125"))
    result = assess_initial_buying_power(plan, exact)
    assert result.available_margin_after_grid == 0


def test_one_cent_short_is_rejected(plan: GridPlan, account: AccountRiskSnapshot) -> None:
    insufficient = replace(account, equity=Decimal("51.1125"))
    with pytest.raises(RiskCheckError, match="insufficient margin"):
        assess_initial_buying_power(plan, insufficient)


def test_funding_debit_can_invalidate_grid(
    plan: GridPlan, account: AccountRiskSnapshot
) -> None:
    initially_valid = replace(account, equity=Decimal("55"))
    assess_initial_buying_power(plan, initially_valid)
    with pytest.raises(RiskCheckError, match="insufficient margin"):
        assess_initial_buying_power(
            plan, replace(initially_valid, unsettled_funding=Decimal("-5"))
        )


def test_rejects_liquidatable_account(plan: GridPlan, account: AccountRiskSnapshot) -> None:
    with pytest.raises(RiskCheckError, match="maintenance margin"):
        assess_initial_buying_power(plan, replace(account, equity=Decimal("10")))


def test_rejects_leverage_above_account_allowance(
    plan: GridPlan, account: AccountRiskSnapshot
) -> None:
    with pytest.raises(RiskCheckError, match="account allowance"):
        assess_initial_buying_power(plan, replace(account, exchange_allowed_leverage=4))
