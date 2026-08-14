from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from hashlib import blake2b


class Side(StrEnum):
    BUY = "buy"
    SELL = "sell"

    @property
    def opposite(self) -> Side:
        return Side.SELL if self is Side.BUY else Side.BUY

    @property
    def position_sign(self) -> Decimal:
        return Decimal(1) if self is Side.BUY else Decimal(-1)


class LiquidityRole(StrEnum):
    """The role of our order in one concrete execution."""

    MAKER = "maker"
    TAKER = "taker"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class InstrumentSpec:
    symbol: str
    size_decimals: int
    max_leverage: int
    minimum_order_size: Decimal
    size_step: Decimal
    price_step: Decimal
    max_open_orders: int

    @property
    def size_quantum(self) -> Decimal:
        return self.size_step

    def is_size_aligned(self, size: Decimal) -> bool:
        return size > 0 and size % self.size_step == 0

    def is_price_aligned(self, price: Decimal) -> bool:
        return price > 0 and price % self.price_step == 0


@dataclass(frozen=True, slots=True)
class OrderSpec:
    client_order_id: str
    symbol: str
    side: Side
    limit_price: Decimal
    quantity: Decimal
    reduce_only: bool = False
    post_only: bool = True

    @property
    def notional(self) -> Decimal:
        return self.limit_price * self.quantity


def deterministic_client_order_id(key: str) -> str:
    """Return a stable positive signed-64-bit Extended ``externalId``."""
    digest = blake2b(key.encode(), digest_size=8).digest()
    # Extended documents externalId inconsistently as string and number. Keep
    # it in the positive signed-int64 range accepted by both representations.
    value = int.from_bytes(digest, byteorder="big") & ((1 << 63) - 1)
    return str(value or 1)
