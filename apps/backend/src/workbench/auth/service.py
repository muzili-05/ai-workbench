"""Async authentication service with off-loop Argon2id, TTL, idle timeout, and touch throttling."""

from __future__ import annotations

import asyncio
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Any, Protocol, cast
from uuid import uuid4

from pwdlib import PasswordHash

from workbench.auth.repository import AuthRepository, AuthSessionRecord, UserRecord
from workbench.config import AuthSettings
from workbench.errors import AppError
from workbench.storage.models import utc_now

MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 128
MAX_EMAIL_LENGTH = 254
MAX_DISPLAY_NAME_LENGTH = 120

_EMAIL_RE = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$"
)


@dataclass(frozen=True, slots=True)
class AuthenticatedSession:
    user: UserRecord
    session: AuthSessionRecord


@dataclass(frozen=True, slots=True)
class IssuedAuthToken:
    access_token: str
    expires_at: datetime
    user: UserRecord
    session: AuthSessionRecord


class _PasswordHasher(Protocol):
    def hash(self, password: str) -> str: ...

    def verify(self, password: str, hash: str) -> bool: ...


class AuthService:
    """Handles registration, login, session verification, and revocation."""

    def __init__(
        self,
        repository: AuthRepository,
        *,
        settings: AuthSettings,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._repository = repository
        self._settings = settings
        self._clock = clock
        self._password_hash: _PasswordHasher = cast(
            _PasswordHasher, cast(Any, PasswordHash).recommended()
        )
        self._dummy_hash: str | None = None

    async def register(
        self,
        *,
        email: str,
        password: str,
        display_name: str,
    ) -> IssuedAuthToken:
        normalized_email = _validate_email(email)
        _validate_password(password)
        normalized_name = _validate_display_name(display_name)

        password_hash = await asyncio.to_thread(self._password_hash.hash, password)
        now = self._clock()
        user = await self._repository.create_user(
            user_id=f"usr_{uuid4().hex}",
            email=normalized_email,
            display_name=normalized_name,
            password_hash=password_hash,
            now=now,
        )
        return await self._issue_session(user=user, now=now)

    async def login(self, *, email: str, password: str) -> IssuedAuthToken:
        normalized_email = _validate_email(email)
        if not password or len(password) > MAX_PASSWORD_LENGTH:
            raise AppError("AUTH_INVALID_CREDENTIALS")

        user = await self._repository.find_user_by_email(email=normalized_email)
        if user is None:
            # Perform dummy Argon2 verify off-loop to reduce email enumeration timing signals.
            dummy = await self._get_dummy_hash()
            await asyncio.to_thread(self._password_hash.verify, password, dummy)
            raise AppError("AUTH_INVALID_CREDENTIALS")

        verified = await asyncio.to_thread(self._password_hash.verify, password, user.password_hash)
        if not verified:
            raise AppError("AUTH_INVALID_CREDENTIALS")

        return await self._issue_session(user=user, now=self._clock())

    async def authenticate_token(self, raw_token: str) -> AuthenticatedSession:
        token = raw_token.strip()
        if not token:
            raise AppError("AUTH_UNAUTHENTICATED")

        found = await self._repository.find_session_with_user_by_token_hash(
            token_hash=hash_access_token(token)
        )
        if found is None:
            raise AppError("AUTH_UNAUTHENTICATED")

        session, user = found
        now = self._clock()
        if session.revoked_at is not None:
            raise AppError("AUTH_SESSION_REVOKED")
        if now >= session.expires_at:
            raise AppError("AUTH_SESSION_EXPIRED")
        idle_deadline = session.last_seen_at + timedelta(
            seconds=self._settings.session_idle_timeout_seconds
        )
        if now >= idle_deadline:
            raise AppError("AUTH_SESSION_EXPIRED")

        throttle = timedelta(seconds=self._settings.touch_throttle_seconds)
        if self._settings.touch_throttle_seconds == 0 or (now - session.last_seen_at) >= throttle:
            await self._repository.touch_session(session_id=session.id, now=now)
            session = AuthSessionRecord(
                id=session.id,
                owner_user_id=session.owner_user_id,
                token_hash=session.token_hash,
                created_at=session.created_at,
                last_seen_at=now,
                expires_at=session.expires_at,
                revoked_at=session.revoked_at,
            )

        return AuthenticatedSession(user=user, session=session)

    async def logout(self, *, session_id: str, owner_user_id: str) -> bool:
        return await self._repository.revoke_session(
            session_id=session_id,
            owner_user_id=owner_user_id,
            now=self._clock(),
        )

    async def logout_all(self, *, owner_user_id: str) -> int:
        return await self._repository.revoke_all_sessions(
            owner_user_id=owner_user_id,
            now=self._clock(),
        )

    async def list_active_sessions(self, *, owner_user_id: str) -> list[AuthSessionRecord]:
        now = self._clock()
        idle_cutoff = now - timedelta(seconds=self._settings.session_idle_timeout_seconds)
        sessions = await self._repository.list_active_sessions(owner_user_id=owner_user_id, now=now)
        return [item for item in sessions if item.last_seen_at > idle_cutoff]

    async def _issue_session(self, *, user: UserRecord, now: datetime) -> IssuedAuthToken:
        raw_token = f"wbt_{secrets.token_urlsafe(32)}"
        expires_at = now + timedelta(seconds=self._settings.session_ttl_seconds)
        session = await self._repository.create_session(
            session_id=f"ses_{uuid4().hex}",
            owner_user_id=user.id,
            token_hash=hash_access_token(raw_token),
            now=now,
            expires_at=expires_at,
        )
        return IssuedAuthToken(
            access_token=raw_token,
            expires_at=expires_at,
            user=user,
            session=session,
        )

    async def _get_dummy_hash(self) -> str:
        if self._dummy_hash is None:
            self._dummy_hash = await asyncio.to_thread(
                self._password_hash.hash,
                "dummy-password-for-constant-time-login",
            )
        return self._dummy_hash


def hash_access_token(raw_token: str) -> str:
    return sha256(raw_token.encode("utf-8")).hexdigest()


def _validate_email(email: str) -> str:
    normalized = email.strip().lower()
    if not normalized or len(normalized) > MAX_EMAIL_LENGTH or not _EMAIL_RE.fullmatch(normalized):
        raise AppError("VALIDATION_INVALID_ARGUMENT", "Please provide a valid email address.")
    return normalized


def _validate_password(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            f"Password must be at least {MIN_PASSWORD_LENGTH} characters long.",
        )
    if len(password) > MAX_PASSWORD_LENGTH:
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            f"Password must not exceed {MAX_PASSWORD_LENGTH} characters.",
        )


def _validate_display_name(display_name: str) -> str:
    normalized = display_name.strip()
    if not normalized or len(normalized) > MAX_DISPLAY_NAME_LENGTH:
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            f"Display name must be between 1 and {MAX_DISPLAY_NAME_LENGTH} characters.",
        )
    return normalized
