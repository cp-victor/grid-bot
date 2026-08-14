from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from grid_bot.extended import (
    AccountEventType,
    ExtendedDataError,
    ExtendedOrderStatus,
    SequenceGapError,
    SequenceTracker,
    parse_account_message,
    parse_l2_book,
    parse_market_snapshot,
)
from grid_bot.models import LiquidityRole, Side

FIXTURES = Path(__file__).parent / "fixtures"


def load(name: str) -> object:
    return json.loads((FIXTURES / name).read_text())


def test_parses_real_extended_btc_market_fixture() -> None:
    snapshot = parse_market_snapshot(load("extended_btc_market.json"), "BTC-USD")
    assert snapshot.instrument.symbol == "BTC-USD"
    assert snapshot.instrument.size_decimals == 5
    assert snapshot.instrument.minimum_order_size == Decimal("0.0001")
    assert snapshot.instrument.size_step == Decimal("0.00001")
    assert snapshot.instrument.price_step == Decimal("1")
    assert snapshot.instrument.max_leverage == 50
    assert snapshot.instrument.max_open_orders == 200
    assert snapshot.mark_price == Decimal("63467.104059375")
    assert snapshot.hourly_funding_rate == Decimal("0.000013")
    assert snapshot.active


def test_parses_real_extended_order_book_without_float_loss() -> None:
    book = parse_l2_book(load("extended_btc_book.json"))
    assert book.market == "BTC-USD"
    assert book.bids[0].price == Decimal("63460")
    assert book.bids[0].quantity == Decimal("16.40275")
    assert book.asks[0].price == Decimal("63461")


def test_trade_message_becomes_exact_maker_execution() -> None:
    message = parse_account_message(load("extended_trade_message.json"))
    assert message.event_type is AccountEventType.TRADE
    trade = message.trades[0]
    assert trade.liquidity_role is LiquidityRole.MAKER
    assert trade.side is Side.BUY
    assert trade.quantity == Decimal("0.00020")
    execution = trade.to_execution()
    assert execution.execution_id == "extended:1784963886257016832"
    assert execution.client_order_id == "12345678901234567890"
    assert execution.fee == Decimal("0.003173")


def test_is_taker_is_independent_from_buy_or_sell_side() -> None:
    raw = load("extended_trade_message.json")
    assert isinstance(raw, dict)
    trade = raw["data"]["trades"][0]
    trade["isTaker"] = True
    trade["side"] = "SELL"
    parsed = parse_account_message(raw).trades[0]
    assert parsed.side is Side.SELL
    assert parsed.liquidity_role is LiquidityRole.TAKER


def test_order_message_preserves_cumulative_fill_for_reconciliation() -> None:
    message = parse_account_message(load("extended_order_message.json"))
    assert message.event_type is AccountEventType.ORDER
    order = message.orders[0]
    assert order.status is ExtendedOrderStatus.PARTIALLY_FILLED
    assert order.cumulative_filled_quantity == Decimal("0.00020")
    assert order.post_only


def test_sequence_tracker_ignores_replay_and_detects_gap() -> None:
    tracker = SequenceTracker()
    assert tracker.observe(40)
    assert not tracker.observe(40)
    assert tracker.observe(41)
    with pytest.raises(SequenceGapError, match="expected 42, got 43"):
        tracker.observe(43)


def test_malformed_or_non_ok_payload_fails_closed() -> None:
    with pytest.raises(ExtendedDataError):
        parse_market_snapshot({"status": "ERROR"}, "BTC-USD")
    with pytest.raises(ExtendedDataError):
        parse_l2_book({"unexpected": True})
    with pytest.raises(ExtendedDataError):
        parse_account_message({"type": "TRADE", "data": {}})


@pytest.mark.parametrize(
    "status",
    [
        ExtendedOrderStatus.FILLED,
        ExtendedOrderStatus.CANCELLED,
        ExtendedOrderStatus.REJECTED,
        ExtendedOrderStatus.EXPIRED,
    ],
)
def test_extended_terminal_order_statuses(status: ExtendedOrderStatus) -> None:
    assert status.terminal
    assert not status.active
