from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from grid_bot.admission import (
    AdmissionConfig,
    AdmissionFullError,
    AdmissionManager,
    InvalidInviteError,
)


class FakeClock:
    def __init__(self) -> None:
        self.value = 1_000.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def protected_manager(clock: FakeClock) -> AdmissionManager:
    return AdmissionManager(
        AdmissionConfig(
            invite_token="a-secure-access-token-with-at-least-32-chars",
            max_sessions=2,
            disconnect_grace_seconds=30,
        ),
        clock=clock,
    )


def test_two_sessions_are_admitted_and_third_is_rejected() -> None:
    clock = FakeClock()
    manager = protected_manager(clock)

    async def exercise() -> None:
        first = await manager.claim(manager.config.invite_token or "", None, "192.0.2.1")
        second = await manager.claim(manager.config.invite_token or "", None, "192.0.2.2")

        assert first != second
        assert await manager.authorize(first)
        assert await manager.authorize(second)
        with pytest.raises(AdmissionFullError):
            await manager.claim(manager.config.invite_token or "", None, "192.0.2.3")

    asyncio.run(exercise())


def test_invalid_magic_link_never_consumes_a_slot() -> None:
    clock = FakeClock()
    manager = protected_manager(clock)

    async def exercise() -> None:
        with pytest.raises(InvalidInviteError):
            await manager.claim("wrong-token", None, "192.0.2.10")
        snapshot = await manager.snapshot()
        assert snapshot.active_sessions == 0

    asyncio.run(exercise())


def test_open_websocket_keeps_lease_and_disconnect_releases_after_grace() -> None:
    clock = FakeClock()
    manager = protected_manager(clock)

    async def exercise() -> None:
        token = manager.config.invite_token or ""
        first = await manager.claim(token, None, "192.0.2.1")
        await manager.claim(token, None, "192.0.2.2")
        assert await manager.websocket_opened(first)

        clock.advance(300)
        # The disconnected lease expires, but the active WebSocket lease remains.
        third = await manager.claim(token, None, "192.0.2.3")
        assert await manager.authorize(first)
        assert await manager.authorize(third)

        await manager.websocket_closed(first)
        clock.advance(29)
        with pytest.raises(AdmissionFullError):
            await manager.claim(token, None, "192.0.2.4")

        clock.advance(2)
        fourth = await manager.claim(token, None, "192.0.2.4")
        assert await manager.authorize(fourth)
        assert not await manager.authorize(first)

    asyncio.run(exercise())


def test_multiple_tabs_share_one_browser_session_slot() -> None:
    clock = FakeClock()
    manager = protected_manager(clock)

    async def exercise() -> None:
        token = manager.config.invite_token or ""
        session_id = await manager.claim(token, None, "192.0.2.1")
        assert await manager.websocket_opened(session_id)
        assert await manager.websocket_opened(session_id)
        same_session = await manager.claim(token, session_id, "192.0.2.1")

        assert same_session == session_id
        assert (await manager.snapshot(session_id)).active_sessions == 1

        await manager.websocket_closed(session_id)
        clock.advance(60)
        assert await manager.authorize(session_id)
        await manager.websocket_closed(session_id)
        clock.advance(31)
        assert not await manager.authorize(session_id)

    asyncio.run(exercise())


def test_deployment_can_require_a_nonempty_invite_token(monkeypatch) -> None:
    monkeypatch.setenv("GRID_BOT_REQUIRE_INVITE_TOKEN", "true")
    monkeypatch.delenv("GRID_BOT_INVITE_TOKEN", raising=False)

    with pytest.raises(ValueError, match="required for this deployment"):
        AdmissionConfig.from_environment()


def test_localhost_can_remain_explicitly_open_without_a_token(monkeypatch) -> None:
    monkeypatch.setenv("GRID_BOT_REQUIRE_INVITE_TOKEN", "false")
    monkeypatch.delenv("GRID_BOT_INVITE_TOKEN", raising=False)
    monkeypatch.delenv("GRID_BOT_MAX_SESSIONS", raising=False)

    config = AdmissionConfig.from_environment()
    assert config.invite_token is None
    assert config.max_sessions == 3


def test_admitted_session_survives_restart_without_persisting_invite_token(
    tmp_path: Path,
) -> None:
    clock = FakeClock()
    state_path = tmp_path / "admission-sessions.json"
    token = "a-secure-access-token-with-at-least-32-chars"
    config = AdmissionConfig(
        invite_token=token,
        max_sessions=2,
        disconnect_grace_seconds=604_800,
        cookie_max_age_seconds=604_800,
        state_path=state_path,
    )

    async def exercise() -> None:
        first_process = AdmissionManager(config, clock=clock)
        session_id = await first_process.claim(token, None, "192.0.2.1")

        second_process = AdmissionManager(config, clock=clock)
        assert await second_process.authorize(session_id, touch=False)
        assert (await second_process.snapshot(session_id)).active_sessions == 1

    asyncio.run(exercise())

    payload = json.loads(state_path.read_text(encoding="utf-8"))
    assert payload["sessions"][0]["session_id"]
    assert token not in state_path.read_text(encoding="utf-8")
    assert state_path.stat().st_mode & 0o777 == 0o600


def test_persisted_session_expires_after_configured_retention(tmp_path: Path) -> None:
    clock = FakeClock()
    state_path = tmp_path / "admission-sessions.json"
    token = "a-secure-access-token-with-at-least-32-chars"
    config = AdmissionConfig(
        invite_token=token,
        disconnect_grace_seconds=604_800,
        cookie_max_age_seconds=604_800,
        state_path=state_path,
    )

    async def exercise() -> None:
        first_process = AdmissionManager(config, clock=clock)
        session_id = await first_process.claim(token, None, "192.0.2.1")
        clock.advance(604_801)

        after_expiry = AdmissionManager(config, clock=clock)
        assert not await after_expiry.authorize(session_id)
        assert (await after_expiry.snapshot()).active_sessions == 0

    asyncio.run(exercise())
