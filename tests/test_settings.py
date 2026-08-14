from decimal import Decimal

import pytest
from pydantic import ValidationError

from grid_bot.settings import BotSettings, ExecutionMode, ExtendedNetwork


def test_safe_paper_defaults_are_explicit() -> None:
    settings = BotSettings()

    assert settings.network is ExtendedNetwork.MAINNET
    assert settings.execution_mode is ExecutionMode.PAPER
    assert settings.lower_price == Decimal("62000")
    assert settings.upper_price == Decimal("65000")
    assert settings.spacing == Decimal("25")
    assert settings.leverage == 2
    assert settings.margin_buffer_ratio == Decimal("0.20")
    assert settings.max_gross_notional == Decimal("1000")
    assert settings.emergency_slippage_bps == 150
    assert settings.max_market_data_recoveries_per_hour == 3


def test_live_execution_cannot_target_mainnet() -> None:
    with pytest.raises(ValidationError, match="restricted to Extended testnet"):
        BotSettings(network="mainnet", execution_mode="live_testnet")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_gross_notional", "0"),
        ("max_abs_position", "-1"),
        ("max_session_loss", "0"),
        ("max_abs_hourly_funding_rate", "0"),
        ("maker_fee_rate", "-0.1"),
    ],
)
def test_safety_values_must_be_positive(field: str, value: str) -> None:
    with pytest.raises(ValidationError):
        BotSettings(**{field: value})


def test_legacy_daily_loss_setting_migrates_to_session_loss() -> None:
    settings = BotSettings.model_validate({"max_daily_loss": "75"})

    assert settings.max_session_loss == Decimal("75")
    assert "max_daily_loss" not in settings.model_dump(mode="json")
