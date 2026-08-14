import asyncio
import json
from decimal import Decimal
from pathlib import Path

import pytest

from grid_bot.engine import DeliveryStatus, EngineError, OrderLifecycle
from grid_bot.extended import MarketSnapshot
from grid_bot.market_data import BboTick
from grid_bot.models import InstrumentSpec, Side
from grid_bot.runtime import (
    BotRuntime,
    BotStatus,
    RuntimeCommandError,
    RuntimeEvent,
    RuntimeEventFile,
    RuntimeStore,
)
from grid_bot.settings import BotSettings, ExtendedNetwork


def instrument() -> InstrumentSpec:
    return InstrumentSpec(
        symbol="BTC-USD",
        size_decimals=5,
        max_leverage=50,
        minimum_order_size=Decimal("0.0001"),
        size_step=Decimal("0.00001"),
        price_step=Decimal("0.1"),
        max_open_orders=200,
    )


def market_snapshot(funding: str = "0.000046") -> MarketSnapshot:
    return MarketSnapshot(
        instrument=instrument(),
        mark_price=Decimal("64000"),
        index_price=Decimal("64001"),
        last_price=Decimal("64000"),
        bid_price=Decimal("63999"),
        ask_price=Decimal("64001"),
        hourly_funding_rate=Decimal(funding),
        open_interest_notional=Decimal("900000"),
        active=True,
    )


def bbo(
    bid: str = "63999",
    ask: str = "64001",
    bid_quantity: str = "1",
    ask_quantity: str = "1",
    timestamp_ms: int = 1_000,
) -> BboTick:
    return BboTick(
        market="BTC-USD",
        bid_price=Decimal(bid),
        bid_quantity=Decimal(bid_quantity),
        ask_price=Decimal(ask),
        ask_quantity=Decimal(ask_quantity),
        timestamp_ms=timestamp_ms,
        sequence=None,
        source="rest_fallback",
    )


def started_runtime(tmp_path: Path, settings: BotSettings | None = None) -> BotRuntime:
    behavior_settings = settings or BotSettings(
        lower_price="60000",
        upper_price="68000",
        spacing="250",
    )
    runtime = BotRuntime(behavior_settings, tmp_path / "state.json")
    runtime.market_snapshot = market_snapshot()
    runtime._start_paper(runtime.market_snapshot, bbo())
    return runtime


def test_paper_partial_fills_create_exact_counter(tmp_path: Path) -> None:
    runtime = started_runtime(tmp_path)
    assert runtime.engine is not None

    runtime._paper_tick(bbo(ask="63750", ask_quantity="0.00005", timestamp_ms=2_000))
    buy = next(
        order
        for order in runtime.engine.orders.values()
        if order.spec.side is Side.BUY and order.spec.limit_price == Decimal("63750")
    )
    assert buy.filled_quantity == Decimal("0.00005")
    assert not runtime.engine.counter_intents
    assert sum(bucket.quantity for bucket in runtime.engine.dust_buckets.values()) == Decimal(
        "0.00005"
    )

    runtime._paper_tick(bbo(ask="63750", ask_quantity="0.00005", timestamp_ms=3_000))

    assert buy.lifecycle is OrderLifecycle.FILLED
    counter = next(iter(runtime.engine.counter_intents.values()))
    assert counter.order.side is Side.SELL
    assert counter.order.limit_price == Decimal("64000")
    assert counter.order.quantity == Decimal("0.00010")
    assert runtime.engine.net_position == Decimal("0.00010")

    runtime._paper_tick(bbo(bid="63999", ask="64001", timestamp_ms=4_000))
    assert counter.status is DeliveryStatus.CONFIRMED

    dashboard = runtime.dashboard_snapshot()
    counter_row = next(
        order
        for order in dashboard["orders"]
        if order["client_order_id"] == counter.intent_id
    )
    assert dashboard["orders"][0]["origin"] == "counter"
    assert counter_row["origin"] == "counter"
    assert counter_row["source_side"] == "buy"
    assert counter_row["source_price"] == "63750.0"
    assert len(counter_row["source_execution_ids"]) == 2
    assert any(order["origin"] == "initial" for order in dashboard["orders"])

    runtime._paper_tick(bbo(bid="64000", ask="64001", timestamp_ms=5_000))
    assert runtime.engine.net_position == 0
    newest_counter = list(runtime.engine.counter_intents.values())[-1]
    assert newest_counter.order.side is Side.BUY
    assert newest_counter.order.quantity == Decimal("0.00010")
    assert newest_counter.order.limit_price == Decimal("63750")


def test_post_only_counter_waits_instead_of_becoming_taker(tmp_path: Path) -> None:
    runtime = started_runtime(tmp_path)
    assert runtime.engine is not None
    runtime._paper_tick(bbo(ask="63750", ask_quantity="1", timestamp_ms=2_000))
    counter = next(iter(runtime.engine.counter_intents.values()))

    runtime._paper_tick(bbo(bid="64001", ask="64002", timestamp_ms=3_000))

    assert counter.status is DeliveryStatus.RETRYABLE
    assert counter.last_error is not None and "post-only" in counter.last_error
    managed = runtime.engine.orders[counter.intent_id]
    assert managed.lifecycle is OrderLifecycle.PLANNED
    assert runtime.engine.taker_filled_quantity == 0


def test_position_guard_halts_after_authoritative_fill(tmp_path: Path) -> None:
    settings = BotSettings(max_abs_position="0.00004")
    runtime = started_runtime(tmp_path, settings)

    runtime._paper_tick(bbo(ask="63750", ask_quantity="0.00005", timestamp_ms=2_000))

    assert runtime.status is BotStatus.HALTED
    assert runtime.engine is not None and runtime.engine.halted
    assert "position" in (runtime.engine.halt_reason or "")
    # The remote fill truth remains recorded even though it crossed a local guard.
    assert runtime.engine.net_position == Decimal("0.00005")


def test_funding_guard_halts_before_new_fill(tmp_path: Path) -> None:
    runtime = BotRuntime(BotSettings(), tmp_path / "state.json")
    runtime.market_snapshot = market_snapshot(funding="0.006")
    runtime._start_paper(runtime.market_snapshot, bbo())

    runtime._paper_tick(bbo(ask="63750", timestamp_ms=2_000))

    assert runtime.status is BotStatus.HALTED
    assert runtime.engine is not None
    assert runtime.engine.net_position == 0
    assert "funding" in (runtime.engine.halt_reason or "")


def test_halt_requires_explicit_stop_before_a_new_start(tmp_path: Path) -> None:
    runtime = started_runtime(tmp_path, BotSettings(max_abs_position="0.00004"))
    runtime._paper_tick(bbo(ask="63750", ask_quantity="0.00005", timestamp_ms=2_000))

    with pytest.raises(RuntimeCommandError, match="acknowledged with Stop"):
        asyncio.run(runtime.start_bot())

    assert runtime.status is BotStatus.HALTED
    asyncio.run(runtime.stop_bot())
    assert runtime.status is BotStatus.STOPPED


def test_fixed_notional_sizing_rounds_down_to_exchange_step(tmp_path: Path) -> None:
    settings = BotSettings(
        lower_price="60000",
        upper_price="68000",
        spacing="250",
        sizing_mode="fixed_notional",
        notional_per_level="10",
    )
    runtime = started_runtime(tmp_path, settings)

    assert runtime.plan is not None
    assert runtime.plan.config.quantity_per_level == Decimal("0.00015")
    assert runtime.plan.instrument.is_size_aligned(runtime.plan.config.quantity_per_level)


def test_gross_notional_guard_rejects_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = BotSettings(max_gross_notional="10")
    runtime = BotRuntime(settings, tmp_path / "state.json")
    runtime.market_snapshot = market_snapshot()
    runtime.latest_bbo = bbo()

    async def current_market_data() -> tuple[MarketSnapshot, BboTick]:
        snapshot = runtime.market_snapshot
        assert snapshot is not None
        return snapshot, bbo()

    monkeypatch.setattr(runtime, "_ensure_market_data", current_market_data)

    with pytest.raises(RuntimeCommandError, match="gross notional"):
        asyncio.run(runtime.start_bot())

    assert runtime.status is BotStatus.STOPPED


def test_dashboard_snapshot_is_json_serializable(tmp_path: Path) -> None:
    runtime = started_runtime(tmp_path)

    payload = runtime.dashboard_snapshot()

    json.dumps(payload)
    assert payload["system"]["live_dispatch_enabled"] is False
    assert Decimal(payload["market"]["projected_next_hour_funding"]) == 0
    assert payload["strategy"]["order_count"] > 0
    assert payload["strategy"]["pivot_price"] == payload["strategy"]["reference_price"]


def test_preflight_explains_required_capital_before_start(tmp_path: Path) -> None:
    runtime = BotRuntime(BotSettings(), tmp_path / "state.json")
    runtime.market_snapshot = market_snapshot()
    asyncio.run(runtime._ingest_tick(bbo()))

    preflight = runtime.dashboard_snapshot()["preflight"]

    assert runtime.status is BotStatus.STOPPED
    assert preflight["status"] == "ready"
    assert preflight["passed"] is True
    assert preflight["order_count"] == 120
    assert preflight["pivot_price"] == preflight["reference_price"]
    assert Decimal(preflight["configured_equity"]) == Decimal("1000")
    assert Decimal(preflight["usable_equity_after_buffer"]) == Decimal("800")
    assert Decimal(preflight["available_buying_power"]) == Decimal("1600")
    assert Decimal(preflight["required_initial_margin"]) == (
        Decimal(preflight["required_worst_side_exposure"]) / Decimal("2")
    )
    assert Decimal(preflight["minimum_equity_with_buffer"]) == (
        Decimal(preflight["required_initial_margin"]) / Decimal("0.8")
    )


def test_preflight_is_blocked_when_local_notional_guard_fails(tmp_path: Path) -> None:
    runtime = BotRuntime(BotSettings(max_gross_notional="10"), tmp_path / "state.json")
    runtime.market_snapshot = market_snapshot()
    asyncio.run(runtime._ingest_tick(bbo()))

    preflight = runtime.dashboard_snapshot()["preflight"]

    assert preflight["status"] == "blocked"
    assert preflight["passed"] is False
    assert "gross notional" in preflight["error"]


def test_preflight_reports_insufficient_margin_without_bricking_dashboard(
    tmp_path: Path,
) -> None:
    runtime = BotRuntime(BotSettings(paper_equity="50"), tmp_path / "state.json")
    runtime.market_snapshot = market_snapshot()
    asyncio.run(runtime._ingest_tick(bbo()))

    payload = runtime.dashboard_snapshot()

    assert payload["preflight"]["status"] == "blocked"
    assert payload["preflight"]["passed"] is False
    assert "insufficient margin" in payload["preflight"]["error"]


def test_preflight_waits_instead_of_approving_stale_bbo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now_ms = 100_000
    monkeypatch.setattr("grid_bot.runtime._now_ms", lambda: now_ms)
    runtime = BotRuntime(BotSettings(stale_market_seconds=10), tmp_path / "state.json")
    runtime.market_snapshot = market_snapshot()
    runtime.latest_bbo = bbo()
    runtime.last_tick_received_ms = now_ms - 10_001

    preflight = runtime.dashboard_snapshot()["preflight"]

    assert preflight["status"] == "waiting_for_market_data"
    assert preflight["passed"] is False
    assert "stale" in preflight["error"]


def test_start_reanchors_grid_to_fresh_rest_bbo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = BotRuntime(BotSettings(), tmp_path / "state.json")
    runtime.market_snapshot = market_snapshot()
    runtime.latest_bbo = bbo(bid="63999", ask="64001")
    fresh_bbo = bbo(bid="64749", ask="64751", timestamp_ms=2_000)

    class FakeClient:
        def __init__(self, _network: ExtendedNetwork) -> None:
            pass

        async def market_snapshot(self, _market: str) -> MarketSnapshot:
            raise AssertionError("cached metadata should be reused")

        async def bbo(self, _market: str, _timestamp_ms: int) -> BboTick:
            return fresh_bbo

        async def close(self) -> None:
            pass

    monkeypatch.setattr("grid_bot.runtime.ExtendedAsyncPublicClient", FakeClient)

    asyncio.run(runtime.start_bot())

    assert runtime.status is BotStatus.RUNNING
    assert runtime.reference_price == Decimal("64750")
    assert runtime.plan is not None and runtime.plan.pivot_price == Decimal("64750")
    assert all(order.limit_price != Decimal("64750") for order in runtime.plan.orders)


def test_resumed_tick_after_blind_gap_reconciles_and_resumes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now_ms = 1_000
    monkeypatch.setattr("grid_bot.runtime._now_ms", lambda: now_ms)
    runtime = started_runtime(
        tmp_path,
        BotSettings(
            lower_price="60000",
            upper_price="68000",
            spacing="250",
            stale_market_seconds=10,
        ),
    )
    assert runtime.engine is not None
    runtime.last_tick_received_ms = now_ms
    crossed_order = next(
        order
        for order in runtime.engine.orders.values()
        if order.spec.side is Side.BUY and order.spec.limit_price == Decimal("63750")
    )
    now_ms += 600_000

    asyncio.run(
        runtime._ingest_tick(
            bbo(ask="63750", ask_quantity="1", timestamp_ms=now_ms)
        )
    )

    assert runtime.status is BotStatus.RUNNING
    assert not runtime.engine.halted
    assert runtime.engine.net_position == Decimal("0.00010")
    assert crossed_order.filled_quantity == Decimal("0.00010")
    assert len(runtime.market_data_recovery_timestamps_ms) == 1
    assert any(event.code == "MARKET_DATA_PAUSED" for event in runtime.events)
    assert any(event.code == "PAPER_GAP_RECONCILIATION" for event in runtime.events)
    assert any(event.code == "MARKET_DATA_RESUMED" for event in runtime.events)


def test_repeated_market_data_gaps_trigger_hard_halt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now_ms = 1_000
    monkeypatch.setattr("grid_bot.runtime._now_ms", lambda: now_ms)
    runtime = started_runtime(
        tmp_path,
        BotSettings(
            stale_market_seconds=10,
            max_market_data_recoveries_per_hour=2,
        ),
    )
    assert runtime.engine is not None
    runtime.last_tick_received_ms = now_ms

    for _ in range(2):
        now_ms += 11_000
        asyncio.run(runtime._ingest_tick(bbo(timestamp_ms=now_ms)))
        assert runtime.status is BotStatus.RUNNING

    now_ms += 11_000
    asyncio.run(runtime._ingest_tick(bbo(timestamp_ms=now_ms)))

    assert runtime.status is BotStatus.HALTED
    assert runtime.engine.halted
    assert len(runtime.market_data_recovery_timestamps_ms) == 2
    assert any(event.code == "MARKET_DATA_FLAPPING" for event in runtime.events)


def test_watchdog_pauses_stale_paper_bot_without_halting_engine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now_ms = 100_000
    monkeypatch.setattr("grid_bot.runtime._now_ms", lambda: now_ms)
    runtime = started_runtime(tmp_path, BotSettings(stale_market_seconds=10))
    assert runtime.engine is not None
    runtime.last_tick_received_ms = now_ms - 10_001

    async def stop_watchdog(_seconds: float) -> None:
        runtime._closed.set()

    monkeypatch.setattr(runtime, "_sleep_or_close", stop_watchdog)

    asyncio.run(runtime._watchdog())

    assert runtime.status is BotStatus.PAUSED_RECONCILING
    assert not runtime.engine.halted
    assert any(event.code == "MARKET_DATA_PAUSED" for event in runtime.events)


def test_runtime_store_round_trip_does_not_need_secrets(tmp_path: Path) -> None:
    store = RuntimeStore(tmp_path / "nested" / "state.json")
    settings = BotSettings(spacing="500", leverage=3)

    store.save_settings(settings)

    assert store.load_settings() == settings
    raw = (tmp_path / "nested" / "state.json").read_text(encoding="utf-8")
    assert "private" not in raw.lower()
    assert not (tmp_path / "nested" / "state.json.tmp").exists()


def test_runtime_event_log_survives_new_runtime_instance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log_path = tmp_path / "logs" / "grid-bot.log"
    monkeypatch.setenv("GRID_BOT_LOG_PATH", str(log_path))
    first = BotRuntime(BotSettings(), tmp_path / "first-state.json")
    second = BotRuntime(BotSettings(), tmp_path / "second-state.json")

    first._event("info", "FIRST_RUNTIME", "first process event")
    second._event("success", "SECOND_RUNTIME", "second process event")

    contents = log_path.read_text(encoding="utf-8")
    assert "INFO FIRST_RUNTIME first process event" in contents
    assert "SUCCESS SECOND_RUNTIME second process event" in contents
    assert contents.count("\n") == 2


def test_runtime_event_log_rotation_bounds_disk_usage(tmp_path: Path) -> None:
    log_path = tmp_path / "grid-bot.log"
    event_file = RuntimeEventFile(log_path, max_bytes=120, backup_count=2)

    for index in range(8):
        event_file.append(
            RuntimeEvent(
                timestamp_ms=1_000 + index,
                severity="info",
                code=f"EVENT_{index}",
                message="x" * 30,
            )
        )

    assert "EVENT_7" in log_path.read_text(encoding="utf-8")
    assert "EVENT_6" in (tmp_path / "grid-bot.log.1").read_text(encoding="utf-8")
    assert "EVENT_5" in (tmp_path / "grid-bot.log.2").read_text(encoding="utf-8")
    assert not (tmp_path / "grid-bot.log.3").exists()
    assert all(path.stat().st_size <= 120 for path in tmp_path.glob("grid-bot.log*"))


def test_live_testnet_fails_closed_without_credentials(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in (
        "EXTENDED_API_KEY",
        "EXTENDED_STARK_PUBLIC_KEY",
        "EXTENDED_STARK_PRIVATE_KEY",
        "EXTENDED_VAULT",
    ):
        monkeypatch.delenv(name, raising=False)
    runtime = BotRuntime(
        BotSettings(network="testnet", execution_mode="live_testnet"),
        tmp_path / "state.json",
    )

    with pytest.raises(RuntimeCommandError, match="server-side"):
        asyncio.run(runtime.start_bot())

    assert runtime.status is BotStatus.STOPPED


def test_websocket_failure_switches_to_reconnect_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = BotRuntime(BotSettings(), tmp_path / "state.json")

    async def failed_stream(_network: ExtendedNetwork, _market: str):
        if False:
            yield bbo()
        raise OSError("simulated WebSocket outage")

    async def stop_after_fallback(
        _network: ExtendedNetwork,
        _market: str,
        _duration: float,
    ) -> None:
        runtime._closed.set()

    monkeypatch.setattr("grid_bot.runtime.stream_bbo", failed_stream)
    monkeypatch.setattr(runtime, "_poll_rest_during_backoff", stop_after_fallback)

    asyncio.run(runtime._orderbook_supervisor())

    assert runtime.reconnect_attempts == 1
    assert runtime.last_ws_error is not None
    assert "simulated WebSocket outage" in runtime.last_ws_error
    assert any(event.code == "WS_FALLBACK" for event in runtime.events)


def test_clean_websocket_close_also_uses_backoff_and_rest_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = BotRuntime(BotSettings(), tmp_path / "state.json")

    async def closed_stream(_network: ExtendedNetwork, _market: str):
        if False:
            yield bbo()

    async def stop_after_fallback(
        _network: ExtendedNetwork,
        _market: str,
        _duration: float,
    ) -> None:
        runtime._closed.set()

    monkeypatch.setattr("grid_bot.runtime.stream_bbo", closed_stream)
    monkeypatch.setattr(runtime, "_poll_rest_during_backoff", stop_after_fallback)

    asyncio.run(runtime._orderbook_supervisor())

    assert runtime.reconnect_attempts == 1
    assert runtime.last_ws_error == "WebSocket stream closed without an error"
    assert any(event.code == "WS_FALLBACK" for event in runtime.events)


def test_engine_error_halts_strategy_without_being_mislabeled_as_feed_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = started_runtime(tmp_path)

    def broken_transition(_tick: BboTick) -> None:
        raise EngineError("simulated domain invariant failure")

    monkeypatch.setattr(runtime, "_paper_tick", broken_transition)

    asyncio.run(runtime._ingest_tick(bbo(timestamp_ms=2_000)))

    assert runtime.status is BotStatus.HALTED
    assert any(event.code == "ENGINE_ERROR" for event in runtime.events)
    assert not any(event.code == "WS_FALLBACK" for event in runtime.events)


def test_rest_fallback_keeps_market_data_fresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = BotRuntime(
        BotSettings(network="testnet", rest_poll_interval_seconds=0.25),
        tmp_path / "state.json",
    )
    fallback_tick = bbo(timestamp_ms=9_000)

    class FakeClient:
        def __init__(self, _network: ExtendedNetwork) -> None:
            pass

        async def bbo(self, _market: str, _timestamp_ms: int) -> BboTick:
            runtime._closed.set()
            return fallback_tick

        async def close(self) -> None:
            pass

    monkeypatch.setattr("grid_bot.runtime.ExtendedAsyncPublicClient", FakeClient)

    asyncio.run(
        runtime._poll_rest_during_backoff(
            ExtendedNetwork.TESTNET,
            "BTC-USD",
            duration_seconds=1,
        )
    )

    assert runtime.latest_bbo == fallback_tick
    assert runtime.is_market_stale is False
