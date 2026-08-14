from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from decimal import Decimal
from typing import Any

from grid_bot.extended import MAINNET_API_URL, TESTNET_API_URL, ExtendedPublicClient


def _json_default(value: Any) -> str:
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(f"cannot serialize {type(value).__name__}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch public Extended market data")
    parser.add_argument("market", nargs="?", default="BTC-USD")
    parser.add_argument("--testnet", action="store_true")
    args = parser.parse_args()
    base_url = TESTNET_API_URL if args.testnet else MAINNET_API_URL
    with ExtendedPublicClient(base_url) as client:
        snapshot = client.market_snapshot(args.market.upper())
        book = client.l2_book(args.market.upper())
    print(
        json.dumps(
            {"market": asdict(snapshot), "book": asdict(book)},
            default=_json_default,
            indent=2,
        )
    )
