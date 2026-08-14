from __future__ import annotations

import asyncio
import json
import os
import secrets
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path


class InvalidInviteError(RuntimeError):
    pass


class AdmissionFullError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class AdmissionConfig:
    invite_token: str | None = None
    max_sessions: int = 3
    disconnect_grace_seconds: float = 604_800.0
    cookie_max_age_seconds: int = 604_800
    cookie_name: str = "grid_access_session"
    state_path: Path | None = None

    @classmethod
    def from_environment(cls) -> AdmissionConfig:
        token = os.environ.get("GRID_BOT_INVITE_TOKEN") or None
        token_required = os.environ.get("GRID_BOT_REQUIRE_INVITE_TOKEN", "false").lower() in {
            "1",
            "true",
            "yes",
        }
        max_sessions = int(os.environ.get("GRID_BOT_MAX_SESSIONS", "3"))
        grace_seconds = float(
            os.environ.get("GRID_BOT_DISCONNECT_GRACE_SECONDS", "604800")
        )
        cookie_max_age = int(os.environ.get("GRID_BOT_SESSION_MAX_AGE_SECONDS", "604800"))
        configured_state_path = os.environ.get("GRID_BOT_ADMISSION_STATE_PATH")
        if token is not None and len(token) < 32:
            raise ValueError("GRID_BOT_INVITE_TOKEN must contain at least 32 characters")
        if token_required and token is None:
            raise ValueError(
                "GRID_BOT_INVITE_TOKEN is required for this deployment"
            )
        if max_sessions <= 0:
            raise ValueError("GRID_BOT_MAX_SESSIONS must be positive")
        if grace_seconds < 0:
            raise ValueError("GRID_BOT_DISCONNECT_GRACE_SECONDS cannot be negative")
        if cookie_max_age <= 0:
            raise ValueError("GRID_BOT_SESSION_MAX_AGE_SECONDS must be positive")
        return cls(
            invite_token=token,
            max_sessions=max_sessions,
            disconnect_grace_seconds=grace_seconds,
            cookie_max_age_seconds=cookie_max_age,
            state_path=Path(configured_state_path) if configured_state_path else None,
        )


@dataclass(slots=True)
class SessionLease:
    session_id: str
    client_ip: str
    last_seen: float
    websocket_count: int = 0


@dataclass(frozen=True, slots=True)
class AdmissionSnapshot:
    enabled: bool
    admitted: bool
    active_sessions: int
    max_sessions: int
    retry_after_seconds: int


class AdmissionManager:
    """Bounded browser admission with optional restart-safe session storage."""

    def __init__(
        self,
        config: AdmissionConfig | None = None,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config or AdmissionConfig.from_environment()
        self._clock = clock
        self._leases = self._load_leases()
        self._lock = asyncio.Lock()
        self._reported_store_error = False

    @property
    def enabled(self) -> bool:
        return self.config.invite_token is not None

    async def claim(
        self,
        invite_token: str,
        existing_session_id: str | None,
        client_ip: str,
    ) -> str:
        if not self.enabled:
            return existing_session_id or secrets.token_urlsafe(32)
        expected = self.config.invite_token
        if expected is None or not secrets.compare_digest(invite_token, expected):
            raise InvalidInviteError("invalid invite token")

        async with self._lock:
            now = self._clock()
            changed = self._prune(now)
            if existing_session_id in self._leases:
                lease = self._leases[existing_session_id]
                lease.last_seen = now
                lease.client_ip = client_ip
                self._persist_leases()
                return lease.session_id
            if len(self._leases) >= self.config.max_sessions:
                if changed:
                    self._persist_leases()
                raise AdmissionFullError("all access sessions are currently occupied")

            session_id = secrets.token_urlsafe(32)
            self._leases[session_id] = SessionLease(session_id, client_ip, now)
            self._persist_leases()
            return session_id

    async def authorize(self, session_id: str | None, *, touch: bool = True) -> bool:
        if not self.enabled:
            return True
        if session_id is None:
            return False
        async with self._lock:
            now = self._clock()
            changed = self._prune(now)
            lease = self._leases.get(session_id)
            if lease is None:
                if changed:
                    self._persist_leases()
                return False
            if touch:
                lease.last_seen = now
                self._persist_leases()
            return True

    async def websocket_opened(self, session_id: str | None) -> bool:
        if not self.enabled:
            return True
        if session_id is None:
            return False
        async with self._lock:
            now = self._clock()
            changed = self._prune(now)
            lease = self._leases.get(session_id)
            if lease is None:
                if changed:
                    self._persist_leases()
                return False
            lease.websocket_count += 1
            lease.last_seen = now
            self._persist_leases()
            return True

    async def websocket_closed(self, session_id: str | None) -> None:
        if not self.enabled or session_id is None:
            return
        async with self._lock:
            lease = self._leases.get(session_id)
            if lease is None:
                return
            lease.websocket_count = max(0, lease.websocket_count - 1)
            lease.last_seen = self._clock()
            self._persist_leases()

    async def snapshot(self, session_id: str | None = None) -> AdmissionSnapshot:
        async with self._lock:
            now = self._clock()
            if self._prune(now):
                self._persist_leases()
            return AdmissionSnapshot(
                enabled=self.enabled,
                admitted=not self.enabled or session_id in self._leases,
                active_sessions=len(self._leases),
                max_sessions=self.config.max_sessions,
                retry_after_seconds=max(1, round(self.config.disconnect_grace_seconds)),
            )

    def _prune(self, now: float) -> bool:
        expired = [
            session_id
            for session_id, lease in self._leases.items()
            if lease.websocket_count == 0
            and now - lease.last_seen > self.config.disconnect_grace_seconds
        ]
        for session_id in expired:
            del self._leases[session_id]
        return bool(expired)

    def _load_leases(self) -> dict[str, SessionLease]:
        path = self.config.state_path
        if path is None or not path.exists():
            return {}
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            leases: dict[str, SessionLease] = {}
            for item in payload["sessions"]:
                session_id = str(item["session_id"])
                leases[session_id] = SessionLease(
                    session_id=session_id,
                    client_ip=str(item["client_ip"]),
                    last_seen=float(item["last_seen"]),
                )
            return leases
        except (OSError, ValueError, KeyError, TypeError):
            return {}

    def _persist_leases(self) -> None:
        path = self.config.state_path
        if path is None:
            return
        temporary = path.with_suffix(f"{path.suffix}.tmp")
        payload = {
            "version": 1,
            "sessions": [
                {
                    "session_id": lease.session_id,
                    "client_ip": lease.client_ip,
                    "last_seen": lease.last_seen,
                }
                for lease in self._leases.values()
            ],
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            temporary.chmod(0o600)
            temporary.replace(path)
        except OSError as error:
            if not self._reported_store_error:
                print(f"admission session store unavailable: {error}", file=sys.stderr)
                self._reported_store_error = True
