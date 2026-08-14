from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict
from starlette.middleware.base import RequestResponseEndpoint

from grid_bot.admission import (
    AdmissionFullError,
    AdmissionManager,
    AdmissionSnapshot,
    InvalidInviteError,
)
from grid_bot.risk import RiskCheckError
from grid_bot.runtime import BotRuntime, RuntimeCommandError
from grid_bot.settings import BotSettings


class InviteClaim(BaseModel):
    model_config = ConfigDict(extra="forbid")

    invite_token: str


def _frontend_dist_path() -> Path:
    configured = os.environ.get("GRID_BOT_FRONTEND_DIST")
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parents[2] / "frontend" / "dist"


def _admission_json(snapshot: AdmissionSnapshot) -> dict[str, object]:
    return {
        "enabled": snapshot.enabled,
        "admitted": snapshot.admitted,
        "active_sessions": snapshot.active_sessions,
        "max_sessions": snapshot.max_sessions,
        "retry_after_seconds": snapshot.retry_after_seconds,
    }


def create_app(
    runtime: BotRuntime | None = None,
    manage_runtime: bool = True,
    admission: AdmissionManager | None = None,
) -> FastAPI:
    bot = runtime or BotRuntime()
    gate = admission or AdmissionManager()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if manage_runtime:
            await bot.start_background()
        try:
            yield
        finally:
            if manage_runtime:
                await bot.close()

    app = FastAPI(
        title="Extended Grid Bot",
        version="0.2.0",
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
        lifespan=lifespan,
    )
    app.state.bot_runtime = bot
    app.state.admission_manager = gate
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
        allow_credentials=False,
        allow_methods=["GET", "PUT", "POST"],
        allow_headers=["Content-Type"],
    )

    public_api_paths = {"/api/health", "/api/admission/status", "/api/admission/claim"}

    @app.middleware("http")
    async def enforce_admission(
        request: Request,
        call_next: RequestResponseEndpoint,
    ) -> Response:
        if (
            gate.enabled
            and request.url.path.startswith("/api/")
            and request.url.path not in public_api_paths
        ):
            session_id = request.cookies.get(gate.config.cookie_name)
            if not await gate.authorize(session_id):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "private access required"},
                )
        return await call_next(request)

    @app.get("/api/health")
    async def health() -> dict[str, object]:
        state = bot.dashboard_snapshot()
        system = state["system"]
        return {
            "ok": system["feed_transport"] != "offline",
            "bot_status": system["bot_status"],
            "feed_transport": system["feed_transport"],
            "market_stale": system["market_stale"],
        }

    @app.get("/api/admission/status")
    async def admission_status(request: Request) -> dict[str, object]:
        session_id = request.cookies.get(gate.config.cookie_name)
        return _admission_json(await gate.snapshot(session_id))

    @app.post("/api/admission/claim")
    async def claim_admission(request: Request, claim: InviteClaim) -> Response:
        existing_session_id = request.cookies.get(gate.config.cookie_name)
        client_ip = request.client.host if request.client is not None else "unknown"
        try:
            session_id = await gate.claim(
                claim.invite_token,
                existing_session_id,
                client_ip,
            )
        except InvalidInviteError as error:
            return JSONResponse(status_code=403, content={"detail": str(error)})
        except AdmissionFullError as error:
            snapshot = await gate.snapshot(existing_session_id)
            return JSONResponse(
                status_code=429,
                headers={"Retry-After": str(snapshot.retry_after_seconds)},
                content={"detail": str(error), **_admission_json(snapshot)},
            )

        snapshot = await gate.snapshot(session_id)
        response = JSONResponse(content=_admission_json(snapshot))
        response.set_cookie(
            key=gate.config.cookie_name,
            value=session_id,
            max_age=gate.config.cookie_max_age_seconds,
            httponly=True,
            secure=request.url.scheme == "https",
            samesite="strict",
            path="/",
        )
        return response

    @app.get("/api/state")
    async def state() -> dict[str, object]:
        return bot.dashboard_snapshot()

    @app.get("/api/config")
    async def config() -> dict[str, object]:
        return bot.settings.model_dump(mode="json")

    @app.put("/api/config")
    async def update_config(settings: BotSettings) -> dict[str, object]:
        try:
            await bot.update_settings(settings)
        except RuntimeCommandError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        return bot.settings.model_dump(mode="json")

    @app.post("/api/bot/start")
    async def start_bot() -> dict[str, object]:
        try:
            await bot.start_bot()
        except (RiskCheckError, RuntimeCommandError, ValueError) as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        return bot.dashboard_snapshot()

    @app.post("/api/bot/stop")
    async def stop_bot() -> dict[str, object]:
        await bot.stop_bot()
        return bot.dashboard_snapshot()

    @app.websocket("/ws/dashboard")
    async def dashboard_socket(socket: WebSocket) -> None:
        session_id = socket.cookies.get(gate.config.cookie_name)
        lease_opened = False
        try:
            if not await gate.websocket_opened(session_id):
                await socket.close(code=4401, reason="private access required")
                return
            lease_opened = True
            await socket.accept()
            while True:
                await socket.send_json(bot.dashboard_snapshot())
                try:
                    message = await asyncio.wait_for(socket.receive(), timeout=0.25)
                except TimeoutError:
                    continue
                if message["type"] == "websocket.disconnect":
                    return
        except (WebSocketDisconnect, RuntimeError):
            return
        finally:
            if lease_opened:
                await gate.websocket_closed(session_id)

    frontend_dist = _frontend_dist_path()
    if frontend_dist.exists():
        app.mount("/", StaticFiles(directory=frontend_dist, html=True), name="dashboard")
    else:

        @app.get("/", response_class=HTMLResponse)
        async def frontend_missing() -> str:
            return """
            <main style="font-family: sans-serif; max-width: 720px; margin: 4rem auto">
              <h1>Extended Grid Bot API is running</h1>
              <p>Build the React UI with <code>cd frontend && npm run build</code>.</p>
              <p><a href="/api/docs">Open API documentation</a></p>
            </main>
            """

    return app


app = create_app()


def main() -> None:
    uvicorn.run("grid_bot.webapp:app", host="0.0.0.0", port=8000)
