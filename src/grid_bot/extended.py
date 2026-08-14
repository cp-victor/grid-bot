from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Any

import httpx

from grid_bot.engine import (
    DeliveryStatus,
    Execution,
    GridEngine,
    OrderLifecycle,
    UnknownOrderError,
)
from grid_bot.models import InstrumentSpec, LiquidityRole, Side

MAINNET_API_URL = "https://api.starknet.extended.exchange/api/v1"
TESTNET_API_URL = "https://api.starknet.sepolia.extended.exchange/api/v1"
DEFAULT_USER_AGENT = "extended-grid-bot/0.1"


class ExtendedDataError(RuntimeError):
    pass


class SequenceGapError(ExtendedDataError):
    pass


@dataclass(frozen=True, slots=True)
class MarketSnapshot:
    instrument: InstrumentSpec
    mark_price: Decimal
    index_price: Decimal
    last_price: Decimal
    bid_price: Decimal
    ask_price: Decimal
    hourly_funding_rate: Decimal
    open_interest_notional: Decimal
    active: bool


@dataclass(frozen=True, slots=True)
class BookLevel:
    price: Decimal
    quantity: Decimal


@dataclass(frozen=True, slots=True)
class OrderBook:
    market: str
    bids: tuple[BookLevel, ...]
    asks: tuple[BookLevel, ...]


class ExtendedOrderStatus(StrEnum):
    NEW = "NEW"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    UNTRIGGERED = "UNTRIGGERED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    TRIGGERED = "TRIGGERED"

    @property
    def active(self) -> bool:
        return self in {
            ExtendedOrderStatus.NEW,
            ExtendedOrderStatus.PARTIALLY_FILLED,
            ExtendedOrderStatus.UNTRIGGERED,
            ExtendedOrderStatus.TRIGGERED,
        }

    @property
    def terminal(self) -> bool:
        return self in {
            ExtendedOrderStatus.FILLED,
            ExtendedOrderStatus.CANCELLED,
            ExtendedOrderStatus.REJECTED,
            ExtendedOrderStatus.EXPIRED,
        }


class TradeType(StrEnum):
    TRADE = "TRADE"
    LIQUIDATION = "LIQUIDATION"
    DELEVERAGE = "DELEVERAGE"


@dataclass(frozen=True, slots=True)
class ExtendedTrade:
    trade_id: str
    exchange_order_id: str
    external_order_id: str
    market: str
    side: Side
    price: Decimal
    quantity: Decimal
    value: Decimal
    fee: Decimal
    liquidity_role: LiquidityRole
    trade_type: TradeType
    timestamp_ms: int

    def to_execution(self) -> Execution:
        return Execution(
            execution_id=f"extended:{self.trade_id}",
            client_order_id=self.external_order_id,
            side=self.side,
            price=self.price,
            quantity=self.quantity,
            timestamp_ms=self.timestamp_ms,
            liquidity_role=self.liquidity_role,
            fee=self.fee,
        )


@dataclass(frozen=True, slots=True)
class ExtendedOrderUpdate:
    exchange_order_id: str
    external_order_id: str
    market: str
    side: Side
    status: ExtendedOrderStatus
    status_reason: str | None
    price: Decimal
    quantity: Decimal
    cumulative_filled_quantity: Decimal
    reduce_only: bool
    post_only: bool
    updated_time_ms: int


class AccountEventType(StrEnum):
    ORDER = "ORDER"
    TRADE = "TRADE"


@dataclass(frozen=True, slots=True)
class AccountEvents:
    event_type: AccountEventType
    sequence: int
    orders: tuple[ExtendedOrderUpdate, ...] = ()
    trades: tuple[ExtendedTrade, ...] = ()


class SequenceTracker:
    """Detect WebSocket gaps; a gap requires reconnect plus REST reconciliation."""

    def __init__(self) -> None:
        self.last_sequence: int | None = None

    def observe(self, sequence: int) -> bool:
        if self.last_sequence is None:
            self.last_sequence = sequence
            return True
        if sequence <= self.last_sequence:
            return False
        if sequence != self.last_sequence + 1:
            raise SequenceGapError(
                f"account stream sequence gap: expected {self.last_sequence + 1}, got {sequence}"
            )
        self.last_sequence = sequence
        return True


@dataclass(frozen=True, slots=True)
class ProjectionResult:
    processed_trade_ids: tuple[str, ...] = ()
    duplicate_or_stale_message: bool = False
    orders_missing_trades: tuple[str, ...] = ()
    unknown_client_order_ids: tuple[str, ...] = ()
    needs_position_reconciliation: bool = False


class ExtendedAccountProjector:
    """Projects pushed account events into the idempotent domain engine."""

    def __init__(self, engine: GridEngine) -> None:
        self.engine = engine
        self.sequence = SequenceTracker()

    def apply(self, events: AccountEvents) -> ProjectionResult:
        if not self.sequence.observe(events.sequence):
            return ProjectionResult(duplicate_or_stale_message=True)

        processed: list[str] = []
        missing: list[str] = []
        unknown: list[str] = []
        needs_position_reconciliation = False

        for trade in events.trades:
            if trade.trade_type is not TradeType.TRADE:
                self.engine.halt_for_liquidation(
                    f"Extended account event {trade.trade_type} requires position reconciliation"
                )
                needs_position_reconciliation = True
                continue
            try:
                self.engine.process_execution(trade.to_execution())
            except UnknownOrderError:
                unknown.append(trade.external_order_id)
                self.engine.halt(
                    f"trade for unmanaged Extended externalId {trade.external_order_id}"
                )
                needs_position_reconciliation = True
            else:
                processed.append(trade.trade_id)

        for order in events.orders:
            managed = self.engine.orders.get(order.external_order_id)
            if managed is None:
                unknown.append(order.external_order_id)
                continue

            if order.cumulative_filled_quantity > managed.filled_quantity:
                missing.append(order.external_order_id)

            intent = self.engine.counter_intents.get(order.external_order_id)
            if order.status.active:
                if intent is not None:
                    self.engine.record_order_confirmation(
                        intent.intent_id,
                        order.exchange_order_id,
                    )
                elif managed.lifecycle not in {
                    OrderLifecycle.PARTIALLY_FILLED,
                    OrderLifecycle.FILLED,
                }:
                    managed.lifecycle = OrderLifecycle.RESTING
                    managed.exchange_order_id = order.exchange_order_id
            elif order.status in {
                ExtendedOrderStatus.REJECTED,
                ExtendedOrderStatus.CANCELLED,
                ExtendedOrderStatus.EXPIRED,
            }:
                managed.lifecycle = OrderLifecycle.CANCELED
                reason = order.status_reason or order.status.value
                if intent is not None:
                    intent.status = DeliveryStatus.CANCELED
                    intent.last_error = reason
                self.engine.halt(
                    f"Extended order {order.external_order_id} ended as "
                    f"{order.status}: {reason}"
                )

        return ProjectionResult(
            processed_trade_ids=tuple(processed),
            orders_missing_trades=tuple(dict.fromkeys(missing)),
            unknown_client_order_ids=tuple(dict.fromkeys(unknown)),
            needs_position_reconciliation=needs_position_reconciliation,
        )


class ExtendedPublicClient:
    """Read-only public client; no Extended account or API key is required."""

    def __init__(
        self,
        base_url: str = MAINNET_API_URL,
        timeout_seconds: float = 10.0,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        self._client = httpx.Client(
            base_url=base_url,
            timeout=timeout_seconds,
            headers={"User-Agent": user_agent},
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> ExtendedPublicClient:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def market_snapshot(self, market: str) -> MarketSnapshot:
        response = self._client.get("/info/markets", params={"market": market})
        response.raise_for_status()
        return parse_market_snapshot(response.json(), market)

    def l2_book(self, market: str) -> OrderBook:
        response = self._client.get(f"/info/markets/{market}/orderbook")
        response.raise_for_status()
        return parse_l2_book(response.json())


def parse_market_snapshot(payload: Any, market: str) -> MarketSnapshot:
    try:
        _require_ok(payload)
        raw_data = payload["data"]
        rows = raw_data if isinstance(raw_data, list) else [raw_data]
        raw = next(row for row in rows if row["name"] == market)
        if raw["type"] != "PERPETUAL":
            raise ExtendedDataError(f"{market} is not a perpetual market")
        config = raw["tradingConfig"]
        stats = raw["marketStats"]
        instrument = InstrumentSpec(
            symbol=raw["name"],
            size_decimals=int(raw["assetPrecision"]),
            max_leverage=int(Decimal(config["maxLeverage"])),
            minimum_order_size=Decimal(config["minOrderSize"]),
            size_step=Decimal(config["minOrderSizeChange"]),
            price_step=Decimal(config["minPriceChange"]),
            max_open_orders=int(config["maxNumOrders"]),
        )
        return MarketSnapshot(
            instrument=instrument,
            mark_price=Decimal(stats["markPrice"]),
            index_price=Decimal(stats["indexPrice"]),
            last_price=Decimal(stats["lastPrice"]),
            bid_price=Decimal(stats["bidPrice"]),
            ask_price=Decimal(stats["askPrice"]),
            hourly_funding_rate=Decimal(stats["fundingRate"]),
            open_interest_notional=Decimal(stats["openInterest"]),
            active=bool(raw["active"]) and raw["status"] == "ACTIVE",
        )
    except ExtendedDataError:
        raise
    except (KeyError, TypeError, ValueError, StopIteration, IndexError) as error:
        raise ExtendedDataError(f"invalid Extended market metadata for {market}") from error


def parse_l2_book(payload: Any) -> OrderBook:
    try:
        _require_ok(payload)
        raw = payload["data"]

        def level(value: dict[str, Any]) -> BookLevel:
            return BookLevel(price=Decimal(value["price"]), quantity=Decimal(value["qty"]))

        return OrderBook(
            market=raw["market"],
            bids=tuple(level(value) for value in raw["bid"]),
            asks=tuple(level(value) for value in raw["ask"]),
        )
    except ExtendedDataError:
        raise
    except (KeyError, TypeError, ValueError) as error:
        raise ExtendedDataError("invalid Extended L2 book payload") from error


def parse_account_message(payload: Any) -> AccountEvents:
    try:
        event_type = AccountEventType(payload["type"])
        sequence = int(payload["seq"])
        if event_type is AccountEventType.ORDER:
            orders = tuple(_parse_order(value) for value in payload["data"]["orders"])
            return AccountEvents(event_type, sequence, orders=orders)
        trades = tuple(_parse_trade(value) for value in payload["data"]["trades"])
        return AccountEvents(event_type, sequence, trades=trades)
    except (KeyError, TypeError, ValueError) as error:
        raise ExtendedDataError("invalid Extended account WebSocket payload") from error


def parse_trade_history(payload: Any) -> tuple[ExtendedTrade, ...]:
    """Parse private REST `Get trades` rows for missed-event reconciliation."""
    try:
        _require_ok(payload)
        return tuple(_parse_trade(value) for value in payload["data"])
    except ExtendedDataError:
        raise
    except (KeyError, TypeError, ValueError) as error:
        raise ExtendedDataError("invalid Extended trades history payload") from error


def _parse_trade(raw: dict[str, Any]) -> ExtendedTrade:
    quantity = raw.get("qty", raw.get("filledQty"))
    price = raw.get("price", raw.get("averagePrice"))
    external_order_id = raw.get("externalOrderId") or raw.get("externalId")
    if quantity is None or price is None or external_order_id is None:
        raise ExtendedDataError("trade is missing price, quantity, or external order id")
    return ExtendedTrade(
        trade_id=str(raw["id"]),
        exchange_order_id=str(raw["orderId"]),
        external_order_id=str(external_order_id),
        market=raw["market"],
        side=Side(raw["side"].lower()),
        price=Decimal(price),
        quantity=Decimal(quantity),
        value=Decimal(raw["value"]),
        fee=Decimal(raw["fee"]),
        liquidity_role=LiquidityRole.TAKER if raw["isTaker"] else LiquidityRole.MAKER,
        trade_type=TradeType(raw["tradeType"]),
        timestamp_ms=int(raw["createdTime"]),
    )


def _parse_order(raw: dict[str, Any]) -> ExtendedOrderUpdate:
    return ExtendedOrderUpdate(
        exchange_order_id=str(raw["id"]),
        external_order_id=str(raw["externalId"]),
        market=raw["market"],
        side=Side(raw["side"].lower()),
        status=ExtendedOrderStatus(raw["status"]),
        status_reason=raw.get("statusReason"),
        price=Decimal(raw["price"]),
        quantity=Decimal(raw["qty"]),
        cumulative_filled_quantity=Decimal(raw.get("filledQty") or "0"),
        reduce_only=bool(raw.get("reduceOnly", False)),
        post_only=bool(raw.get("postOnly", False)),
        updated_time_ms=int(raw["updatedTime"]),
    )


def _require_ok(payload: Any) -> None:
    if not isinstance(payload, dict) or payload.get("status") != "OK":
        raise ExtendedDataError("Extended API returned a non-OK response")
