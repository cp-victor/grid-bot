import asyncio
import json
from decimal import Decimal
from typing import Any

import pytest

from grid_bot.extended import ExtendedDataError
from grid_bot.market_data import (
    MAINNET_STREAM_URL,
    TESTNET_STREAM_URL,
    WEBSOCKET_PING_INTERVAL_SECONDS,
    WEBSOCKET_PING_TIMEOUT_SECONDS,
    WEBSOCKET_USER_AGENT,
    parse_bbo_message,
    rest_base_url,
    stream_base_url,
    stream_bbo,
)
from grid_bot.settings import ExtendedNetwork


def test_parse_real_extended_depth_one_shape() -> None:
    tick = parse_bbo_message(
        {
            "type": "SNAPSHOT",
            "data": {
                "t": "SNAPSHOT",
                "m": "BTC-USD",
                "b": [{"q": "9.29830", "p": "63447"}],
                "a": [{"q": "6.54966", "p": "63448"}],
                "d": "1",
            },
            "ts": 1786669999209,
            "seq": 1,
        }
    )

    assert tick.market == "BTC-USD"
    assert tick.bid_price == Decimal("63447")
    assert tick.ask_quantity == Decimal("6.54966")
    assert tick.sequence == 1
    assert tick.source == "websocket"


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {},
        {"data": {"m": "BTC-USD", "b": [], "a": []}, "ts": 1},
        {"data": {"m": "BTC-USD", "b": [{"p": "x", "q": "1"}], "a": []}, "ts": 1},
    ],
)
def test_invalid_bbo_message_is_rejected(payload: object) -> None:
    with pytest.raises(ExtendedDataError):
        parse_bbo_message(payload)


def test_partial_delta_is_never_treated_as_a_depth_one_snapshot() -> None:
    with pytest.raises(ExtendedDataError, match="not a full snapshot"):
        parse_bbo_message(
            {
                "type": "DELTA",
                "data": {
                    "t": "DELTA",
                    "m": "BTC-USD",
                    "b": [{"q": "1", "p": "62000"}],
                    "a": [],
                },
                "ts": 1,
                "seq": 2,
            }
        )


def test_network_endpoint_selection_is_not_ambiguous() -> None:
    assert "sepolia" in rest_base_url(ExtendedNetwork.TESTNET)
    assert TESTNET_STREAM_URL == (
        "wss://starknet.sepolia.extended.exchange/stream.extended.exchange/v1"
    )
    assert MAINNET_STREAM_URL == (
        "wss://api.starknet.extended.exchange/stream.extended.exchange/v1"
    )
    assert stream_base_url(ExtendedNetwork.TESTNET) == TESTNET_STREAM_URL
    assert stream_base_url(ExtendedNetwork.MAINNET) == MAINNET_STREAM_URL


def test_testnet_stream_uses_expected_url_user_agent_and_heartbeat(monkeypatch) -> None:
    captured: dict[str, Any] = {}
    message = json.dumps(
        {
            "type": "SNAPSHOT",
            "data": {
                "m": "BTC-USD",
                "b": [{"q": "1", "p": "62000"}],
                "a": [{"q": "2", "p": "62001"}],
            },
            "ts": 1,
            "seq": 1,
        }
    )

    class FakeSocket:
        def __init__(self) -> None:
            self._messages = iter((message,))

        def __aiter__(self):
            return self

        async def __anext__(self) -> str:
            try:
                return next(self._messages)
            except StopIteration:
                raise StopAsyncIteration from None

    class FakeConnection:
        async def __aenter__(self) -> FakeSocket:
            return FakeSocket()

        async def __aexit__(self, *_args: object) -> None:
            return None

    def fake_connect(url: str, **kwargs: Any) -> FakeConnection:
        captured["url"] = url
        captured["kwargs"] = kwargs
        return FakeConnection()

    monkeypatch.setattr("grid_bot.market_data.websockets.connect", fake_connect)

    async def receive_one() -> None:
        iterator = stream_bbo(ExtendedNetwork.TESTNET, "BTC-USD")
        tick = await anext(iterator)
        assert tick.bid_price == Decimal("62000")
        await iterator.aclose()

    asyncio.run(receive_one())

    assert captured["url"] == f"{TESTNET_STREAM_URL}/orderbooks/BTC-USD?depth=1"
    assert captured["kwargs"]["additional_headers"] == {
        "User-Agent": WEBSOCKET_USER_AGENT
    }
    assert captured["kwargs"]["ping_interval"] == WEBSOCKET_PING_INTERVAL_SECONDS
    assert captured["kwargs"]["ping_timeout"] == WEBSOCKET_PING_TIMEOUT_SECONDS
