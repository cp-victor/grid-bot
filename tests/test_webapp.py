import asyncio
from decimal import Decimal
from pathlib import Path

import httpx

from grid_bot.admission import AdmissionConfig, AdmissionManager
from grid_bot.extended import MarketSnapshot
from grid_bot.market_data import BboTick
from grid_bot.models import InstrumentSpec
from grid_bot.runtime import BotRuntime
from grid_bot.settings import BotSettings
from grid_bot.webapp import create_app


def open_admission() -> AdmissionManager:
    return AdmissionManager(AdmissionConfig())


class FakeClock:
    def __init__(self) -> None:
        self.value = 1_000.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def market_snapshot() -> MarketSnapshot:
    instrument = InstrumentSpec(
        symbol="BTC-USD",
        size_decimals=5,
        max_leverage=50,
        minimum_order_size=Decimal("0.0001"),
        size_step=Decimal("0.00001"),
        price_step=Decimal("0.1"),
        max_open_orders=200,
    )
    return MarketSnapshot(
        instrument=instrument,
        mark_price=Decimal("64000"),
        index_price=Decimal("64001"),
        last_price=Decimal("64000"),
        bid_price=Decimal("63999"),
        ask_price=Decimal("64001"),
        hourly_funding_rate=Decimal("0.000046"),
        open_interest_notional=Decimal("900000"),
        active=True,
    )


def bbo() -> BboTick:
    return BboTick(
        market="BTC-USD",
        bid_price=Decimal("63999"),
        bid_quantity=Decimal("1"),
        ask_price=Decimal("64001"),
        ask_quantity=Decimal("1"),
        timestamp_ms=1_000,
        sequence=None,
        source="rest_fallback",
    )


def test_configured_container_frontend_directory_is_mounted(
    tmp_path: Path,
    monkeypatch,
) -> None:
    frontend_dist = tmp_path / "app" / "frontend" / "dist"
    frontend_dist.mkdir(parents=True)
    frontend_dist.joinpath("index.html").write_text(
        "<h1>container dashboard</h1>", encoding="utf-8"
    )
    monkeypatch.setenv("GRID_BOT_FRONTEND_DIST", str(frontend_dist))
    app = create_app(
        BotRuntime(BotSettings(), tmp_path / "state.json"),
        manage_runtime=False,
        admission=open_admission(),
    )
    dashboard_route = next(route for route in app.routes if route.name == "dashboard")

    assert Path(dashboard_route.app.directory) == frontend_dist


def test_api_exposes_state_and_controls_paper_bot(
    tmp_path: Path,
    monkeypatch,
) -> None:
    runtime = BotRuntime(BotSettings(), tmp_path / "state.json")
    runtime.market_snapshot = market_snapshot()
    runtime.latest_bbo = bbo()

    async def current_market_data() -> tuple[MarketSnapshot, BboTick]:
        snapshot = runtime.market_snapshot
        assert snapshot is not None
        return snapshot, bbo()

    monkeypatch.setattr(runtime, "_ensure_market_data", current_market_data)
    app = create_app(runtime, manage_runtime=False, admission=open_admission())

    async def exercise() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            state = await client.get("/api/state")
            assert state.status_code == 200
            assert state.json()["system"]["bot_status"] == "stopped"

            started = await client.post("/api/bot/start")
            assert started.status_code == 200
            assert started.json()["system"]["bot_status"] == "running"

            config = (await client.get("/api/config")).json()
            config["spacing"] = "500"
            rejected = await client.put("/api/config", json=config)
            assert rejected.status_code == 409

            stopped = await client.post("/api/bot/stop")
            assert stopped.status_code == 200
            assert stopped.json()["system"]["bot_status"] == "stopped"

            saved = await client.put("/api/config", json=config)
            assert saved.status_code == 200
            assert saved.json()["spacing"] == "500"

    asyncio.run(exercise())


def test_api_rejects_invalid_strategy_input(tmp_path: Path) -> None:
    runtime = BotRuntime(BotSettings(), tmp_path / "state.json")
    app = create_app(runtime, manage_runtime=False, admission=open_admission())

    async def exercise() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            config = (await client.get("/api/config")).json()
            config["lower_price"] = config["upper_price"]
            return await client.put("/api/config", json=config)

    response = asyncio.run(exercise())
    assert response.status_code == 422


def test_insufficient_margin_keeps_state_and_health_available_and_blocks_start(
    tmp_path: Path,
    monkeypatch,
) -> None:
    runtime = BotRuntime(BotSettings(paper_equity="50"), tmp_path / "state.json")
    runtime.market_snapshot = market_snapshot()
    asyncio.run(runtime._ingest_tick(bbo()))

    async def current_market_data() -> tuple[MarketSnapshot, BboTick]:
        snapshot = runtime.market_snapshot
        assert snapshot is not None
        return snapshot, bbo()

    monkeypatch.setattr(runtime, "_ensure_market_data", current_market_data)
    app = create_app(runtime, manage_runtime=False, admission=open_admission())

    async def exercise() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            state = await client.get("/api/state")
            health = await client.get("/api/health")
            started = await client.post("/api/bot/start")

            assert state.status_code == 200
            assert state.json()["preflight"]["status"] == "blocked"
            assert health.status_code == 200
            assert started.status_code == 409
            assert "insufficient margin" in started.text

    asyncio.run(exercise())


def test_magic_link_protects_api_and_limits_active_browser_sessions(
    tmp_path: Path,
    monkeypatch,
) -> None:
    token = "private-access-token-that-is-longer-than-32-characters"
    clock = FakeClock()
    admission = AdmissionManager(
        AdmissionConfig(
            invite_token=token,
            max_sessions=2,
            disconnect_grace_seconds=30,
        ),
        clock=clock,
    )
    runtime = BotRuntime(BotSettings(), tmp_path / "state.json")
    runtime.market_snapshot = market_snapshot()
    runtime.latest_bbo = bbo()

    async def current_market_data() -> tuple[MarketSnapshot, BboTick]:
        snapshot = runtime.market_snapshot
        assert snapshot is not None
        return snapshot, bbo()

    monkeypatch.setattr(runtime, "_ensure_market_data", current_market_data)
    app = create_app(runtime, manage_runtime=False, admission=admission)

    async def exercise() -> None:
        transport = httpx.ASGITransport(app=app)
        async with (
            httpx.AsyncClient(transport=transport, base_url="https://test") as first,
            httpx.AsyncClient(transport=transport, base_url="https://test") as second,
            httpx.AsyncClient(transport=transport, base_url="https://test") as third,
        ):
            assert (await first.get("/api/state")).status_code == 401
            assert (await first.post(
                "/api/admission/claim", json={"invite_token": "wrong"}
            )).status_code == 403

            first_claim = await first.post(
                "/api/admission/claim", json={"invite_token": token}
            )
            second_claim = await second.post(
                "/api/admission/claim", json={"invite_token": token}
            )
            full = await third.post(
                "/api/admission/claim", json={"invite_token": token}
            )

            assert first_claim.status_code == 200
            assert "HttpOnly" in first_claim.headers["set-cookie"]
            assert "Secure" in first_claim.headers["set-cookie"]
            assert second_claim.status_code == 200
            assert full.status_code == 429
            assert full.json()["active_sessions"] == 2
            assert full.json()["max_sessions"] == 2
            assert token not in full.text
            assert (await first.get("/api/state")).status_code == 200
            assert (await first.post("/api/bot/start")).status_code == 200
            shared_state = await second.get("/api/state")
            assert shared_state.json()["system"]["bot_status"] == "running"

            clock.advance(31)
            admitted_after_disconnect_timeout = await third.post(
                "/api/admission/claim", json={"invite_token": token}
            )
            assert admitted_after_disconnect_timeout.status_code == 200

    asyncio.run(exercise())


def test_failed_websocket_handshake_releases_admission_lease(tmp_path: Path) -> None:
    token = "private-access-token-that-is-longer-than-32-characters"
    clock = FakeClock()
    admission = AdmissionManager(
        AdmissionConfig(
            invite_token=token,
            max_sessions=2,
            disconnect_grace_seconds=30,
        ),
        clock=clock,
    )
    app = create_app(
        BotRuntime(BotSettings(), tmp_path / "state.json"),
        manage_runtime=False,
        admission=admission,
    )
    endpoint = next(
        route.endpoint
        for route in app.routes
        if getattr(route, "path", None) == "/ws/dashboard"
    )

    async def exercise() -> None:
        session_id = await admission.claim(token, None, "192.0.2.1")

        class FailedHandshake:
            def __init__(self) -> None:
                self.cookies = {admission.config.cookie_name: session_id}

            async def close(self, **_kwargs: object) -> None:
                pass

            async def accept(self) -> None:
                raise RuntimeError("browser disconnected during handshake")

        await endpoint(FailedHandshake())
        clock.advance(31)

        assert (await admission.snapshot()).active_sessions == 0

    asyncio.run(exercise())
