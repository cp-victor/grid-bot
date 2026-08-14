from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx
import websockets

from grid_bot.extended import (
    DEFAULT_USER_AGENT,
    MAINNET_API_URL,
    TESTNET_API_URL,
    ExtendedDataError,
    MarketSnapshot,
    parse_l2_book,
    parse_market_snapshot,
)
from grid_bot.settings import ExtendedNetwork

MAINNET_STREAM_URL = "wss://api.starknet.extended.exchange/stream.extended.exchange/v1"
# Extended intentionally uses a different WebSocket host shape on testnet.
TESTNET_STREAM_URL = "wss://starknet.sepolia.extended.exchange/stream.extended.exchange/v1"
WEBSOCKET_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36"
)
WEBSOCKET_PING_INTERVAL_SECONDS = 15
WEBSOCKET_PING_TIMEOUT_SECONDS = 10


@dataclass(frozen=True, slots=True)
class BboTick:
    market: str
    bid_price: Decimal
    bid_quantity: Decimal
    ask_price: Decimal
    ask_quantity: Decimal
    timestamp_ms: int
    sequence: int | None
    source: str


def rest_base_url(network: ExtendedNetwork) -> str:
    return TESTNET_API_URL if network is ExtendedNetwork.TESTNET else MAINNET_API_URL


def stream_base_url(network: ExtendedNetwork) -> str:
    return TESTNET_STREAM_URL if network is ExtendedNetwork.TESTNET else MAINNET_STREAM_URL


def parse_bbo_message(payload: Any) -> BboTick:
    """Parse Extended's public depth=1 order-book snapshot."""
    try:
        if not isinstance(payload, dict):
            raise ExtendedDataError("order-book WebSocket message is not an object")
        if payload.get("type") != "SNAPSHOT":
            raise ExtendedDataError(
                "Extended depth=1 order-book update was not a full snapshot"
            )
        raw = payload["data"]
        if raw.get("t") not in {None, "SNAPSHOT"}:
            raise ExtendedDataError(
                "Extended depth=1 order-book payload was not a full snapshot"
            )
        bids = raw["b"]
        asks = raw["a"]
        if not bids or not asks:
            raise ExtendedDataError("order-book WebSocket snapshot has an empty side")
        return BboTick(
            market=str(raw["m"]),
            bid_price=Decimal(bids[0]["p"]),
            bid_quantity=Decimal(bids[0]["q"]),
            ask_price=Decimal(asks[0]["p"]),
            ask_quantity=Decimal(asks[0]["q"]),
            timestamp_ms=int(payload["ts"]),
            sequence=int(payload["seq"]) if payload.get("seq") is not None else None,
            source="websocket",
        )
    except ExtendedDataError:
        raise
    except (KeyError, TypeError, ValueError, IndexError) as error:
        raise ExtendedDataError("invalid Extended depth=1 WebSocket payload") from error


class ExtendedAsyncPublicClient:
    def __init__(
        self,
        network: ExtendedNetwork,
        timeout_seconds: float = 10.0,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        self._client = httpx.AsyncClient(
            base_url=rest_base_url(network),
            timeout=timeout_seconds,
            headers={"User-Agent": user_agent},
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def market_snapshot(self, market: str) -> MarketSnapshot:
        response = await self._client.get("/info/markets", params={"market": market})
        response.raise_for_status()
        return parse_market_snapshot(response.json(), market)

    async def bbo(self, market: str, timestamp_ms: int) -> BboTick:
        response = await self._client.get(f"/info/markets/{market}/orderbook")
        response.raise_for_status()
        book = parse_l2_book(response.json())
        if not book.bids or not book.asks:
            raise ExtendedDataError("Extended REST order book has an empty side")
        return BboTick(
            market=book.market,
            bid_price=book.bids[0].price,
            bid_quantity=book.bids[0].quantity,
            ask_price=book.asks[0].price,
            ask_quantity=book.asks[0].quantity,
            timestamp_ms=timestamp_ms,
            sequence=None,
            source="rest_fallback",
        )


async def stream_bbo(
    network: ExtendedNetwork,
    market: str,
    user_agent: str = WEBSOCKET_USER_AGENT,
) -> AsyncIterator[BboTick]:
    url = f"{stream_base_url(network)}/orderbooks/{market}?depth=1"
    # The library answers Extended's server pings. Client-side pings also make
    # half-open connections observable, so the runtime can fall back to REST
    # instead of remaining paused behind a socket that no longer receives data.
    async with websockets.connect(
        url,
        additional_headers={"User-Agent": user_agent},
        ping_interval=WEBSOCKET_PING_INTERVAL_SECONDS,
        ping_timeout=WEBSOCKET_PING_TIMEOUT_SECONDS,
        open_timeout=10,
        close_timeout=5,
        max_queue=32,
    ) as socket:
        async for raw_message in socket:
            payload = json.loads(raw_message)
            if payload.get("type") == "DELTA":
                raise ExtendedDataError(
                    "unexpected DELTA on Extended depth=1 stream; reconnect required"
                )
            if payload.get("type") != "SNAPSHOT":
                continue
            yield parse_bbo_message(payload)
