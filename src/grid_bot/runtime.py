from __future__ import annotations

import asyncio
import json
import os
import random
import sys
import time
from collections import deque
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any

from grid_bot.engine import (
    DeliveryStatus,
    EngineError,
    Execution,
    GridEngine,
    ManagedOrder,
    OrderLifecycle,
)
from grid_bot.extended import MarketSnapshot
from grid_bot.grid import GridConfig, GridPlan, build_grid_plan
from grid_bot.market_data import BboTick, ExtendedAsyncPublicClient, stream_bbo
from grid_bot.models import InstrumentSpec, LiquidityRole, Side
from grid_bot.risk import (
    AccountRiskSnapshot,
    BuyingPowerAssessment,
    RiskCheckError,
    assess_initial_buying_power,
)
from grid_bot.settings import BotSettings, ExecutionMode, ExtendedNetwork, SizingMode


class RuntimeCommandError(RuntimeError):
    pass


class BotStatus(StrEnum):
    STOPPED = "stopped"
    STARTING = "starting"
    RUNNING = "running"
    PAUSED_RECONCILING = "paused_reconciling"
    HALTED = "halted"


class FeedTransport(StrEnum):
    CONNECTING = "connecting"
    WEBSOCKET = "websocket"
    REST_FALLBACK = "rest_fallback"
    OFFLINE = "offline"


@dataclass(frozen=True, slots=True)
class RuntimeEvent:
    timestamp_ms: int
    severity: str
    code: str
    message: str


class RuntimeEventFile:
    """Append runtime events to a bounded, human-readable text log."""

    def __init__(self, path: Path, max_bytes: int, backup_count: int) -> None:
        if max_bytes <= 0 or backup_count <= 0:
            raise ValueError("runtime log rotation values must be positive")
        self.path = path
        self.max_bytes = max_bytes
        self.backup_count = backup_count
        self._reported_error = False

    @classmethod
    def from_environment(cls) -> RuntimeEventFile | None:
        configured_path = os.environ.get("GRID_BOT_LOG_PATH")
        if not configured_path:
            return None
        return cls(
            Path(configured_path),
            int(os.environ.get("GRID_BOT_LOG_MAX_BYTES", "5000000")),
            int(os.environ.get("GRID_BOT_LOG_BACKUP_COUNT", "5")),
        )

    def append(self, event: RuntimeEvent) -> None:
        timestamp = datetime.fromtimestamp(event.timestamp_ms / 1000, tz=UTC)
        rendered_timestamp = timestamp.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        message = event.message.replace("\r", "\\r").replace("\n", "\\n")
        line = f"{rendered_timestamp} {event.severity.upper()} {event.code} {message}\n"
        encoded_size = len(line.encode("utf-8"))
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.exists() and self.path.stat().st_size + encoded_size > self.max_bytes:
                self._rotate()
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(line)
        except OSError as error:
            if not self._reported_error:
                print(f"runtime event log unavailable: {error}", file=sys.stderr)
                self._reported_error = True

    def _rotate(self) -> None:
        oldest = self.path.with_name(f"{self.path.name}.{self.backup_count}")
        oldest.unlink(missing_ok=True)
        for index in range(self.backup_count - 1, 0, -1):
            source = self.path.with_name(f"{self.path.name}.{index}")
            if source.exists():
                source.replace(self.path.with_name(f"{self.path.name}.{index + 1}"))
        self.path.replace(self.path.with_name(f"{self.path.name}.1"))


@dataclass(frozen=True, slots=True)
class PreflightCalculation:
    reference_price: Decimal
    plan: GridPlan
    assessment: BuyingPowerAssessment


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _decimal_json(value: Decimal | None) -> str | None:
    return str(value) if value is not None else None


class RuntimeStore:
    """Small atomic config store; secrets are intentionally never persisted here."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load_settings(self) -> BotSettings | None:
        if not self.path.exists():
            return None
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            return BotSettings.model_validate(raw["settings"])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def save_settings(self, settings: BotSettings) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(f"{self.path.suffix}.tmp")
        payload = {"version": 1, "settings": settings.model_dump(mode="json")}
        temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        temporary.replace(self.path)


class BotRuntime:
    """Async market-data supervisor and deliberately isolated paper executor."""

    def __init__(
        self,
        settings: BotSettings | None = None,
        state_path: Path | None = None,
    ) -> None:
        configured_path = state_path or Path(
            os.environ.get("GRID_BOT_STATE_PATH", "var/runtime-state.json")
        )
        self.store = RuntimeStore(configured_path)
        self.event_file = RuntimeEventFile.from_environment()
        self.settings = settings or self.store.load_settings() or BotSettings()
        self.status = BotStatus.STOPPED
        self.feed_transport = FeedTransport.CONNECTING
        self.market_snapshot: MarketSnapshot | None = None
        self.latest_bbo: BboTick | None = None
        self.last_tick_received_ms: int | None = None
        self.last_ws_error: str | None = None
        self.reconnect_attempts = 0

        self.plan: GridPlan | None = None
        self.engine: GridEngine | None = None
        self.risk_assessment: BuyingPowerAssessment | None = None
        self.reference_price: Decimal | None = None
        self.starting_equity = self.settings.paper_equity
        self.quote_cash = Decimal(0)
        self.fill_sequence = 0

        self.timeline: deque[dict[str, Any]] = deque(maxlen=360)
        self.fills: deque[dict[str, Any]] = deque(maxlen=200)
        self.events: deque[RuntimeEvent] = deque(maxlen=200)
        self.market_data_recovery_timestamps_ms: deque[int] = deque(maxlen=100)
        self._last_timeline_sample_ms = 0
        self._closed = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []
        self._command_lock = asyncio.Lock()
        self._auto_start_pending = self.settings.auto_start_paper

    @property
    def live_credentials_configured(self) -> bool:
        names = (
            "EXTENDED_API_KEY",
            "EXTENDED_STARK_PUBLIC_KEY",
            "EXTENDED_STARK_PRIVATE_KEY",
            "EXTENDED_VAULT",
        )
        return all(os.environ.get(name) for name in names)

    async def start_background(self) -> None:
        if self._tasks:
            return
        self._closed.clear()
        self._tasks = [
            asyncio.create_task(self._orderbook_supervisor(), name="extended-orderbook"),
            asyncio.create_task(self._metadata_supervisor(), name="extended-metadata"),
            asyncio.create_task(self._watchdog(), name="grid-bot-watchdog"),
        ]
        self._event("info", "RUNTIME_STARTED", "Extended market-data supervisor started")

    async def close(self) -> None:
        self._closed.set()
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        self.feed_transport = FeedTransport.OFFLINE

    async def update_settings(self, settings: BotSettings) -> None:
        async with self._command_lock:
            if self.status in {
                BotStatus.STARTING,
                BotStatus.RUNNING,
                BotStatus.PAUSED_RECONCILING,
            }:
                raise RuntimeCommandError("stop the bot before changing strategy settings")
            network_changed = settings.network is not self.settings.network
            market_changed = settings.market != self.settings.market
            self.settings = settings
            self.starting_equity = settings.paper_equity
            self.store.save_settings(settings)
            if network_changed or market_changed:
                self.market_snapshot = None
                self.latest_bbo = None
                self.last_tick_received_ms = None
                self.feed_transport = FeedTransport.CONNECTING
            self._event("info", "CONFIG_UPDATED", "Strategy and safety settings saved")

    async def start_bot(self) -> None:
        async with self._command_lock:
            if self.status in {
                BotStatus.STARTING,
                BotStatus.RUNNING,
                BotStatus.PAUSED_RECONCILING,
            }:
                return
            if self.status is BotStatus.HALTED:
                raise RuntimeCommandError(
                    "risk halt must be acknowledged with Stop before starting a new grid"
                )
            self.status = BotStatus.STARTING
            try:
                if self.settings.execution_mode is ExecutionMode.LIVE_TESTNET:
                    if not self.live_credentials_configured:
                        raise RuntimeCommandError(
                            "live testnet requires server-side Extended API/Stark credentials"
                        )
                    raise RuntimeCommandError(
                        "credentials were detected, but signed testnet order dispatch is not "
                        "enabled yet"
                    )
                snapshot, bbo = await self._ensure_market_data()
                self._start_paper(snapshot, bbo)
            except Exception:
                self.status = BotStatus.STOPPED
                raise

    async def stop_bot(self) -> None:
        async with self._command_lock:
            if self.status is BotStatus.STOPPED:
                return
            self.status = BotStatus.STOPPED
            self._event(
                "warning",
                "BOT_STOPPED",
                "Paper execution stopped; simulated open orders are retained for inspection",
            )

    async def _ensure_market_data(self) -> tuple[MarketSnapshot, BboTick]:
        network = self.settings.network
        client = ExtendedAsyncPublicClient(network)
        try:
            snapshot = self.market_snapshot or await client.market_snapshot(self.settings.market)
            # Starting a grid is a state-changing decision. Always obtain a new
            # REST snapshot instead of allowing an old cached BBO to become the
            # pivot simply because the stream was previously connected.
            bbo = await client.bbo(self.settings.market, _now_ms())
        finally:
            await client.close()
        self.market_snapshot = snapshot
        await self._ingest_tick(bbo)
        return snapshot, bbo

    def _start_paper(self, snapshot: MarketSnapshot, bbo: BboTick) -> None:
        preflight = self._calculate_preflight(snapshot, bbo)
        plan = preflight.plan
        assessment = preflight.assessment
        reference = preflight.reference_price

        engine = GridEngine(plan)
        for managed in engine.orders.values():
            managed.lifecycle = OrderLifecycle.RESTING
            managed.exchange_order_id = f"paper-{managed.spec.client_order_id}"

        self.plan = plan
        self.engine = engine
        self.risk_assessment = assessment
        self.reference_price = reference
        self.starting_equity = self.settings.paper_equity
        self.quote_cash = Decimal(0)
        self.fill_sequence = 0
        self.fills.clear()
        self.status = BotStatus.RUNNING
        self._auto_start_pending = False
        self._event(
            "success",
            "PAPER_GRID_STARTED",
            f"Paper grid started with {len(plan.orders)} post-only orders around "
            f"vacant pivot {plan.pivot_price}",
        )

    def _calculate_preflight(
        self,
        snapshot: MarketSnapshot,
        bbo: BboTick,
    ) -> PreflightCalculation:
        if not snapshot.active:
            raise RuntimeCommandError(f"Extended market {self.settings.market} is not active")
        reference = self._aligned_midpoint(snapshot.instrument, bbo)
        quantity = self._quantity_for(snapshot.instrument, reference)
        config = GridConfig(
            symbol=self.settings.market,
            lower_price=self.settings.lower_price,
            upper_price=self.settings.upper_price,
            spacing=self.settings.spacing,
            quantity_per_level=quantity,
            leverage=self.settings.leverage,
            margin_buffer_ratio=self.settings.margin_buffer_ratio,
        )
        plan = build_grid_plan(config, snapshot.instrument, reference)
        if plan.required_initial_notional > self.settings.max_gross_notional:
            raise RuntimeCommandError(
                "grid gross notional exceeds configured local guard: "
                f"{plan.required_initial_notional} > {self.settings.max_gross_notional}"
            )
        account = AccountRiskSnapshot(
            equity=self.settings.paper_equity,
            unsettled_funding=Decimal(0),
            position_value=Decimal(0),
            open_buy_order_notional=Decimal(0),
            open_sell_order_notional=Decimal(0),
            other_markets_initial_margin=Decimal(0),
            exchange_allowed_leverage=snapshot.instrument.max_leverage,
            maintenance_margin_required=Decimal(0),
        )
        assessment = assess_initial_buying_power(plan, account)
        return PreflightCalculation(reference, plan, assessment)

    def _aligned_midpoint(self, instrument: InstrumentSpec, bbo: BboTick) -> Decimal:
        midpoint = (bbo.bid_price + bbo.ask_price) / Decimal(2)
        aligned = midpoint - (midpoint % instrument.price_step)
        if not self.settings.lower_price <= aligned <= self.settings.upper_price:
            raise RuntimeCommandError(
                f"current BBO midpoint {aligned} is outside the configured grid range"
            )
        return aligned

    def _quantity_for(self, instrument: InstrumentSpec, reference: Decimal) -> Decimal:
        if self.settings.sizing_mode is SizingMode.FIXED_BASE:
            return self.settings.quantity_per_level
        raw = self.settings.notional_per_level / reference
        return raw - (raw % instrument.size_step)

    async def _ingest_tick(self, tick: BboTick) -> None:
        if tick.market != self.settings.market:
            return
        received_at_ms = _now_ms()
        previous_received_ms = self.last_tick_received_ms
        blind_gap_seconds = (
            None
            if previous_received_ms is None
            else (received_at_ms - previous_received_ms) / 1000
        )
        self.latest_bbo = tick
        self.last_tick_received_ms = received_at_ms
        if tick.timestamp_ms - self._last_timeline_sample_ms >= 250:
            mark = self.market_snapshot.mark_price if self.market_snapshot else None
            self.timeline.append(
                {
                    "timestamp_ms": tick.timestamp_ms,
                    "bid": str(tick.bid_price),
                    "ask": str(tick.ask_price),
                    "mark": _decimal_json(mark),
                    "source": tick.source,
                }
            )
            self._last_timeline_sample_ms = tick.timestamp_ms
        try:
            if self.status is BotStatus.RUNNING:
                if (
                    blind_gap_seconds is not None
                    and blind_gap_seconds > self.settings.stale_market_seconds
                ):
                    self._pause_for_market_data(
                        f"market data gap of {blind_gap_seconds:.3f}s exceeded the configured "
                        f"{self.settings.stale_market_seconds:.3f}s limit",
                    )
                else:
                    self._paper_tick(tick)
            if self.status is BotStatus.PAUSED_RECONCILING:
                self._recover_paper_from_market_data_gap(tick, blind_gap_seconds)
        except EngineError as error:
            self._halt("ENGINE_ERROR", f"grid state transition failed: {error}")

    def _pause_for_market_data(self, reason: str) -> None:
        if self.status is not BotStatus.RUNNING:
            return
        now_ms = _now_ms()
        recent_recoveries = self._recent_market_data_recoveries(now_ms)
        limit = self.settings.max_market_data_recoveries_per_hour
        if len(recent_recoveries) >= limit:
            self._halt(
                "MARKET_DATA_FLAPPING",
                f"market data recovery limit of {limit} per hour was reached: {reason}",
            )
            return
        self.status = BotStatus.PAUSED_RECONCILING
        self._event(
            "warning",
            "MARKET_DATA_PAUSED",
            f"{reason}; paper execution paused pending a fresh BBO",
        )

    def _recover_paper_from_market_data_gap(
        self,
        tick: BboTick,
        gap_seconds: float | None,
    ) -> None:
        if self.status is not BotStatus.PAUSED_RECONCILING:
            return
        self._event(
            "warning",
            "PAPER_GAP_RECONCILIATION",
            "Applying the fresh BBO to resting paper orders before resuming",
        )
        fill_sequence_before = self.fill_sequence
        self._paper_tick(tick)
        if self.engine is None or self.engine.halted:
            return
        recovered_at_ms = _now_ms()
        self.market_data_recovery_timestamps_ms.append(recovered_at_ms)
        applied_fills = self.fill_sequence - fill_sequence_before
        self.status = BotStatus.RUNNING
        gap_label = "unknown" if gap_seconds is None else f"{gap_seconds:.3f}s"
        self._event(
            "success",
            "MARKET_DATA_RESUMED",
            f"Paper execution resumed after {gap_label} gap; "
            f"{applied_fills} currently marketable fill(s) reconciled",
        )

    def _recent_market_data_recoveries(self, now_ms: int | None = None) -> tuple[int, ...]:
        cutoff_ms = (now_ms if now_ms is not None else _now_ms()) - 3_600_000
        while (
            self.market_data_recovery_timestamps_ms
            and self.market_data_recovery_timestamps_ms[0] < cutoff_ms
        ):
            self.market_data_recovery_timestamps_ms.popleft()
        return tuple(self.market_data_recovery_timestamps_ms)

    def _paper_tick(self, tick: BboTick) -> None:
        engine = self.engine
        if engine is None or engine.halted:
            return
        snapshot = self.market_snapshot
        if (
            snapshot
            and abs(snapshot.hourly_funding_rate)
            > self.settings.max_abs_hourly_funding_rate
        ):
            self._halt(
                "FUNDING_GUARD",
                f"hourly funding {snapshot.hourly_funding_rate} exceeded configured guard",
            )
            return

        self._activate_safe_counters(tick)
        buy_liquidity = tick.ask_quantity
        sell_liquidity = tick.bid_quantity
        candidates = sorted(
            engine.orders.values(),
            key=lambda managed: (
                managed.spec.side.value,
                -managed.spec.limit_price
                if managed.spec.side is Side.BUY
                else managed.spec.limit_price,
            ),
        )
        for managed in candidates:
            if managed.lifecycle not in {OrderLifecycle.RESTING, OrderLifecycle.PARTIALLY_FILLED}:
                continue
            if managed.spec.side is Side.BUY:
                if tick.ask_price > managed.spec.limit_price or buy_liquidity <= 0:
                    continue
                quantity = min(managed.remaining_quantity, buy_liquidity)
                buy_liquidity -= quantity
            else:
                if tick.bid_price < managed.spec.limit_price or sell_liquidity <= 0:
                    continue
                quantity = min(managed.remaining_quantity, sell_liquidity)
                sell_liquidity -= quantity
            self._paper_fill(managed, quantity, tick.timestamp_ms)
            if engine.halted:
                return

    def _activate_safe_counters(self, tick: BboTick) -> None:
        if self.engine is None:
            return
        for intent in self.engine.submission_candidates():
            order = intent.order
            blockers = self.engine.self_cross_blockers(order)
            if blockers:
                reason = (
                    "paper self-cross guard: waiting for own opposing order(s) at "
                    f"{order.limit_price}"
                )
                if intent.last_error != reason:
                    self._event(
                        "warning",
                        "SELF_CROSS_WAIT",
                        f"Counter {intent.intent_id} is deferred until the opposing "
                        "paper order is no longer active",
                    )
                self.engine.record_submission_deferred(intent.intent_id, reason)
                continue
            would_cross = (
                order.side is Side.BUY and order.limit_price >= tick.ask_price
            ) or (order.side is Side.SELL and order.limit_price <= tick.bid_price)
            if would_cross:
                reason = "paper post-only guard: order would cross current BBO"
                if intent.last_error != reason:
                    intent.status = DeliveryStatus.RETRYABLE
                    intent.last_error = reason
                    self._event(
                        "warning",
                        "POST_ONLY_WAIT",
                        f"Counter {intent.intent_id} waits because it would cross the book",
                    )
                continue
            exchange_id = f"paper-{intent.intent_id}"
            self.engine.record_rest_acceptance(intent.intent_id, exchange_id)
            self.engine.record_order_confirmation(intent.intent_id, exchange_id)
            self._event(
                "info",
                "COUNTER_RESTING",
                f"{order.side.value.upper()} {order.quantity} @ {order.limit_price}",
            )

    def _paper_fill(self, managed: ManagedOrder, quantity: Decimal, timestamp_ms: int) -> None:
        if self.engine is None or quantity <= 0:
            return
        self.fill_sequence += 1
        order = managed.spec
        fee = order.limit_price * quantity * self.settings.maker_fee_rate
        execution = Execution(
            execution_id=f"paper:{timestamp_ms}:{self.fill_sequence}",
            client_order_id=order.client_order_id,
            side=order.side,
            price=order.limit_price,
            quantity=quantity,
            timestamp_ms=timestamp_ms,
            liquidity_role=LiquidityRole.MAKER,
            fee=fee,
        )
        result = self.engine.process_execution(execution)
        signed_notional = order.side.position_sign * order.limit_price * quantity
        self.quote_cash -= signed_notional
        self.fills.appendleft(
            {
                "execution_id": execution.execution_id,
                "order_id": order.client_order_id,
                "side": order.side.value,
                "price": str(order.limit_price),
                "quantity": str(quantity),
                "fee": str(fee),
                "liquidity_role": "maker",
                "timestamp_ms": timestamp_ms,
                "counter_intent_id": result.counter_intent_id,
            }
        )
        self._event(
            "success",
            "PAPER_FILL",
            f"{order.side.value.upper()} fill {quantity} BTC @ {order.limit_price}",
        )
        if abs(self.engine.net_position) > self.settings.max_abs_position:
            self._halt(
                "POSITION_GUARD",
                f"position {self.engine.net_position} exceeded configured absolute limit",
            )
        elif self._paper_pnl() <= -self.settings.max_session_loss:
            self._halt("SESSION_LOSS_GUARD", "paper session loss guard was reached")

    def _paper_pnl(self) -> Decimal:
        mark = self.market_snapshot.mark_price if self.market_snapshot else None
        if self.engine is None or mark is None:
            return Decimal(0)
        return self.quote_cash + (self.engine.net_position * mark) - self.engine.paid_fees

    def _halt(self, code: str, message: str) -> None:
        if self.engine is not None:
            self.engine.halt(message)
        self.status = BotStatus.HALTED
        self._event("error", code, message)

    async def _metadata_supervisor(self) -> None:
        while not self._closed.is_set():
            network = self.settings.network
            market = self.settings.market
            client = ExtendedAsyncPublicClient(network)
            try:
                snapshot = await client.market_snapshot(market)
                if network is self.settings.network and market == self.settings.market:
                    self.market_snapshot = snapshot
                    if self._auto_start_pending and self.latest_bbo is not None:
                        try:
                            await self.start_bot()
                        except (RuntimeCommandError, ValueError) as error:
                            self._auto_start_pending = False
                            self._event("error", "AUTO_START_FAILED", str(error))
            except Exception as error:
                self._event_once("warning", "METADATA_ERROR", str(error))
            finally:
                await client.close()
            await self._sleep_or_close(self.settings.metadata_poll_interval_seconds)

    async def _orderbook_supervisor(self) -> None:
        backoff = 1.0
        while not self._closed.is_set():
            network = self.settings.network
            market = self.settings.market
            self.feed_transport = FeedTransport.CONNECTING
            try:
                async for tick in stream_bbo(network, market):
                    if network is not self.settings.network or market != self.settings.market:
                        break
                    self.feed_transport = FeedTransport.WEBSOCKET
                    self.last_ws_error = None
                    self.reconnect_attempts = 0
                    backoff = 1.0
                    await self._ingest_tick(tick)
                    if self._closed.is_set():
                        return
            except asyncio.CancelledError:
                raise
            except Exception as error:
                backoff = await self._enter_rest_fallback(
                    network,
                    market,
                    f"{type(error).__name__}: {error}",
                    backoff,
                )
            else:
                if self._closed.is_set():
                    return
                if network is self.settings.network and market == self.settings.market:
                    backoff = await self._enter_rest_fallback(
                        network,
                        market,
                        "WebSocket stream closed without an error",
                        backoff,
                    )

    async def _enter_rest_fallback(
        self,
        network: ExtendedNetwork,
        market: str,
        error: str,
        backoff: float,
    ) -> float:
        self.last_ws_error = error
        self.reconnect_attempts += 1
        self.feed_transport = FeedTransport.REST_FALLBACK
        self._event_once(
            "warning",
            "WS_FALLBACK",
            f"WebSocket unavailable; using REST order-book polling ({error})",
        )
        await self._poll_rest_during_backoff(network, market, backoff)
        return min(
            self.settings.reconnect_max_seconds,
            backoff * 2 + random.uniform(0, 0.5),
        )

    async def _poll_rest_during_backoff(
        self,
        network: ExtendedNetwork,
        market: str,
        duration_seconds: float,
    ) -> None:
        client = ExtendedAsyncPublicClient(network)
        deadline = time.monotonic() + duration_seconds
        try:
            while (
                not self._closed.is_set()
                and time.monotonic() < deadline
                and network is self.settings.network
                and market == self.settings.market
            ):
                try:
                    tick = await client.bbo(market, _now_ms())
                    await self._ingest_tick(tick)
                except Exception as error:
                    self.feed_transport = FeedTransport.OFFLINE
                    self._event_once("error", "REST_FALLBACK_ERROR", str(error))
                await self._sleep_or_close(self.settings.rest_poll_interval_seconds)
        finally:
            await client.close()

    async def _watchdog(self) -> None:
        while not self._closed.is_set():
            if self.status is BotStatus.RUNNING and self.is_market_stale:
                self._pause_for_market_data("market data became stale")
            await self._sleep_or_close(1.0)

    async def _sleep_or_close(self, seconds: float) -> None:
        with suppress(TimeoutError):
            await asyncio.wait_for(self._closed.wait(), timeout=seconds)

    @property
    def is_market_stale(self) -> bool:
        if self.last_tick_received_ms is None:
            return True
        return (_now_ms() - self.last_tick_received_ms) / 1000 > self.settings.stale_market_seconds

    def _event(self, severity: str, code: str, message: str) -> None:
        event = RuntimeEvent(_now_ms(), severity, code, message[:500])
        self.events.appendleft(event)
        if self.event_file is not None:
            self.event_file.append(event)

    def _event_once(self, severity: str, code: str, message: str) -> None:
        if self.events and self.events[0].code == code and self.events[0].message == message[:500]:
            return
        self._event(severity, code, message)

    def dashboard_snapshot(self) -> dict[str, Any]:
        snapshot = self.market_snapshot
        bbo = self.latest_bbo
        engine = self.engine
        plan = self.plan
        mark = snapshot.mark_price if snapshot else None
        net_position = engine.net_position if engine else Decimal(0)
        funding_rate = snapshot.hourly_funding_rate if snapshot else None
        projected_funding = (
            -(net_position * mark * funding_rate)
            if mark is not None and funding_rate is not None
            else None
        )
        orders = []
        if engine:
            fills_by_id = {
                str(fill["execution_id"]): fill
                for fill in self.fills
            }
            for managed in sorted(
                engine.orders.values(),
                key=lambda item: (
                    item.spec.client_order_id not in engine.counter_intents,
                    -item.spec.limit_price,
                ),
            ):
                intent = engine.counter_intents.get(managed.spec.client_order_id)
                source_fill = (
                    fills_by_id.get(intent.source_execution_ids[0])
                    if intent and intent.source_execution_ids
                    else None
                )
                orders.append(
                    {
                        "client_order_id": managed.spec.client_order_id,
                        "exchange_order_id": managed.exchange_order_id,
                        "side": managed.spec.side.value,
                        "price": str(managed.spec.limit_price),
                        "quantity": str(managed.spec.quantity),
                        "filled_quantity": str(managed.filled_quantity),
                        "remaining_quantity": str(managed.remaining_quantity),
                        "lifecycle": managed.lifecycle.value,
                        "delivery_status": intent.status.value if intent else "confirmed",
                        "post_only": managed.spec.post_only,
                        "origin": "counter" if intent else "initial",
                        "source_execution_ids": (
                            list(intent.source_execution_ids) if intent else []
                        ),
                        "source_side": source_fill["side"] if source_fill else None,
                        "source_price": source_fill["price"] if source_fill else None,
                    }
                )
        assessment = self.risk_assessment
        preflight = self._preflight_snapshot()
        return {
            "server_time_ms": _now_ms(),
            "system": {
                "bot_status": self.status.value,
                "feed_transport": self.feed_transport.value,
                "market_stale": self.is_market_stale,
                "last_tick_received_ms": self.last_tick_received_ms,
                "last_ws_error": self.last_ws_error,
                "reconnect_attempts": self.reconnect_attempts,
                "market_data_recoveries_last_hour": len(
                    self._recent_market_data_recoveries()
                ),
                "live_credentials_configured": self.live_credentials_configured,
                "live_dispatch_enabled": False,
            },
            "settings": self.settings.model_dump(mode="json"),
            "market": {
                "symbol": self.settings.market,
                "active": snapshot.active if snapshot else None,
                "bid": _decimal_json(bbo.bid_price if bbo else None),
                "bid_quantity": _decimal_json(bbo.bid_quantity if bbo else None),
                "ask": _decimal_json(bbo.ask_price if bbo else None),
                "ask_quantity": _decimal_json(bbo.ask_quantity if bbo else None),
                "mark": _decimal_json(mark),
                "index": _decimal_json(snapshot.index_price if snapshot else None),
                "last": _decimal_json(snapshot.last_price if snapshot else None),
                "hourly_funding_rate": _decimal_json(funding_rate),
                "projected_next_hour_funding": _decimal_json(projected_funding),
                "open_interest_notional": _decimal_json(
                    snapshot.open_interest_notional if snapshot else None
                ),
                "price_step": _decimal_json(snapshot.instrument.price_step if snapshot else None),
                "size_step": _decimal_json(snapshot.instrument.size_step if snapshot else None),
                "minimum_order_size": _decimal_json(
                    snapshot.instrument.minimum_order_size if snapshot else None
                ),
            },
            "strategy": {
                "reference_price": _decimal_json(self.reference_price),
                "pivot_price": _decimal_json(plan.pivot_price if plan else None),
                "order_count": len(plan.orders) if plan else 0,
                "gross_notional": _decimal_json(
                    plan.required_initial_notional if plan else None
                ),
                "buy_notional": _decimal_json(plan.buy_notional if plan else None),
                "sell_notional": _decimal_json(plan.sell_notional if plan else None),
            },
            "preflight": preflight,
            "performance": {
                "starting_equity": str(self.starting_equity),
                "estimated_equity": str(self.starting_equity + self._paper_pnl()),
                "paper_pnl": str(self._paper_pnl()),
                "net_position": str(net_position),
                "paid_fees": str(engine.paid_fees if engine else Decimal(0)),
                "maker_filled_quantity": str(
                    engine.maker_filled_quantity if engine else Decimal(0)
                ),
                "taker_filled_quantity": str(
                    engine.taker_filled_quantity if engine else Decimal(0)
                ),
                "halt_reason": engine.halt_reason if engine else None,
            },
            "risk": {
                "usable_equity_after_buffer": _decimal_json(
                    assessment.usable_equity_after_buffer if assessment else None
                ),
                "required_initial_margin": _decimal_json(
                    assessment.total_initial_margin if assessment else None
                ),
                "available_margin_after_grid": _decimal_json(
                    assessment.available_margin_after_grid if assessment else None
                ),
            },
            "timeline": list(self.timeline),
            "orders": orders,
            "fills": list(self.fills),
            "events": [
                {
                    "timestamp_ms": event.timestamp_ms,
                    "severity": event.severity,
                    "code": event.code,
                    "message": event.message,
                }
                for event in self.events
            ],
        }

    def _preflight_snapshot(self) -> dict[str, Any]:
        if self.market_snapshot is None or self.latest_bbo is None:
            return {
                "status": "waiting_for_market_data",
                "passed": False,
                "error": "Waiting for current Extended metadata and BBO",
            }
        if self.is_market_stale:
            return {
                "status": "waiting_for_market_data",
                "passed": False,
                "error": "Latest Extended BBO is stale; waiting for a fresh market update",
            }
        try:
            calculation = self._calculate_preflight(self.market_snapshot, self.latest_bbo)
        except (RiskCheckError, RuntimeCommandError, ValueError) as error:
            return {
                "status": "blocked",
                "passed": False,
                "error": str(error),
            }

        plan = calculation.plan
        assessment = calculation.assessment
        leverage = Decimal(plan.config.leverage)
        available_buying_power = assessment.usable_equity_after_buffer * leverage
        remaining_buying_power = available_buying_power - assessment.required_market_exposure
        equity_denominator = Decimal(1) - plan.config.margin_buffer_ratio
        minimum_equity = assessment.total_initial_margin / equity_denominator
        limiting_side = (
            "buy"
            if assessment.projected_long_exposure >= assessment.projected_short_exposure
            else "sell"
        )
        return {
            "status": "ready",
            "passed": True,
            "error": None,
            "reference_price": str(calculation.reference_price),
            "pivot_price": str(plan.pivot_price),
            "order_count": len(plan.orders),
            "gross_order_notional": str(plan.required_initial_notional),
            "buy_order_notional": str(plan.buy_notional),
            "sell_order_notional": str(plan.sell_notional),
            "limiting_side": limiting_side,
            "required_worst_side_exposure": str(assessment.required_market_exposure),
            "configured_equity": str(assessment.effective_equity),
            "margin_buffer_ratio": str(plan.config.margin_buffer_ratio),
            "margin_buffer_amount": str(
                assessment.effective_equity - assessment.usable_equity_after_buffer
            ),
            "usable_equity_after_buffer": str(assessment.usable_equity_after_buffer),
            "leverage": plan.config.leverage,
            "available_buying_power": str(available_buying_power),
            "remaining_buying_power": str(remaining_buying_power),
            "required_initial_margin": str(assessment.total_initial_margin),
            "minimum_equity_with_buffer": str(minimum_equity),
            "available_margin_after_grid": str(assessment.available_margin_after_grid),
        }
