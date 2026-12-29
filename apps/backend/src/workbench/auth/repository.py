"""Auth repository protocol and SQLAlchemy implementation."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol, cast

import sqlalchemy as sa
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from workbench.errors import AppError
from workbench.storage.models import (
    AuthSessionModel,
    UserModel,
    ensure_utc,
    optional_utc,
)


@dataclass(frozen=True, slots=True)
class UserRecord:
    id: str
    email: str
    display_name: str
    password_hash: str
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class AuthSessionRecord:
    id: str
    owner_user_id: str
    token_hash: str
    created_at: datetime
    last_seen_at: datetime
    expires_at: datetime
    revoked_at: datetime | None


class AuthRepository(Protocol):
    async def create_user(
        self,
        *,
        user_id: str,
        email: str,
        display_name: str,
        password_hash: str,
        now: datetime,
    ) -> UserRecord: ...

    async def find_user_by_email(self, *, email: str) -> UserRecord | None: ...

    async def create_session(
        self,
        *,
        session_id: str,
        owner_user_id: str,
        token_hash: str,
        now: datetime,
        expires_at: datetime,
    ) -> AuthSessionRecord: ...

    async def find_session_with_user_by_token_hash(
        self, *, token_hash: str
    ) -> tuple[AuthSessionRecord, UserRecord] | None: ...

    async def touch_session(self, *, session_id: str, now: datetime) -> None: ...

    async def revoke_session(
        self, *, session_id: str, owner_user_id: str, now: datetime
    ) -> bool: ...

    async def revoke_all_sessions(self, *, owner_user_id: str, now: datetime) -> int: ...

    async def list_active_sessions(
        self, *, owner_user_id: str, now: datetime
    ) -> list[AuthSessionRecord]: ...


class SqlAlchemyAuthRepository:
    """SQLAlchemy-backed auth repository compatible with SQLite and PostgreSQL."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def create_user(
        self,
        *,
        user_id: str,
        email: str,
        display_name: str,
        password_hash: str,
        now: datetime,
    ) -> UserRecord:
        model = UserModel(
            id=user_id,
            email=email,
            display_name=display_name,
            password_hash=password_hash,
            created_at=now,
            updated_at=now,
        )
        async with self._session_factory() as session:
            session.add(model)
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise AppError(
                    "BUSINESS_CONFLICT",
                    "An account with this email already exists.",
                ) from exc
        return _to_user_record(model)

    async def find_user_by_email(self, *, email: str) -> UserRecord | None:
        async with self._session_factory() as session:
            result = await session.execute(sa.select(UserModel).where(UserModel.email == email))
            row = result.scalar_one_or_none()
            return _to_user_record(row) if row is not None else None

    async def create_session(
        self,
        *,
        session_id: str,
        owner_user_id: str,
        token_hash: str,
        now: datetime,
        expires_at: datetime,
    ) -> AuthSessionRecord:
        model = AuthSessionModel(
            id=session_id,
            owner_user_id=owner_user_id,
            token_hash=token_hash,
            created_at=now,
            last_seen_at=now,
            expires_at=expires_at,
            revoked_at=None,
        )
        async with self._session_factory() as session:
            session.add(model)
            await session.commit()
        return _to_session_record(model)

    async def find_session_with_user_by_token_hash(
        self, *, token_hash: str
    ) -> tuple[AuthSessionRecord, UserRecord] | None:
        stmt = (
            sa.select(AuthSessionModel, UserModel)
            .join(UserModel, AuthSessionModel.owner_user_id == UserModel.id)
            .where(AuthSessionModel.token_hash == token_hash)
        )
        async with self._session_factory() as session:
            result = await session.execute(stmt)
            row = result.one_or_none()
            if row is None:
                return None
            session_model, user_model = row
            return _to_session_record(session_model), _to_user_record(user_model)

    async def touch_session(self, *, session_id: str, now: datetime) -> None:
        stmt = (
            sa.update(AuthSessionModel)
            .where(AuthSessionModel.id == session_id)
            .values(last_seen_at=now)
        )
        async with self._session_factory() as session:
            await session.execute(stmt)
            await session.commit()

    async def revoke_session(
        self, *, session_id: str, owner_user_id: str, now: datetime
    ) -> bool:
        stmt = (
            sa.update(AuthSessionModel)
            .where(
                AuthSessionModel.id == session_id,
                AuthSessionModel.owner_user_id == owner_user_id,
                AuthSessionModel.revoked_at.is_(None),
            )
            .values(revoked_at=now)
        )
        async with self._session_factory() as session:
            result = cast(CursorResult[Any], await session.execute(stmt))
            await session.commit()
            return int(result.rowcount or 0) > 0

    async def revoke_all_sessions(self, *, owner_user_id: str, now: datetime) -> int:
        stmt = (
            sa.update(AuthSessionModel)
            .where(
                AuthSessionModel.owner_user_id == owner_user_id,
                AuthSessionModel.revoked_at.is_(None),
            )
            .values(revoked_at=now)
        )
        async with self._session_factory() as session:
            result = cast(CursorResult[Any], await session.execute(stmt))
            await session.commit()
            return int(result.rowcount or 0)

    async def list_active_sessions(
        self, *, owner_user_id: str, now: datetime
    ) -> list[AuthSessionRecord]:
        stmt = (
            sa.select(AuthSessionModel)
            .where(
                AuthSessionModel.owner_user_id == owner_user_id,
                AuthSessionModel.revoked_at.is_(None),
                AuthSessionModel.expires_at > now,
            )
            .order_by(AuthSessionModel.last_seen_at.desc())
        )
        async with self._session_factory() as session:
            result = await session.execute(stmt)
            return [_to_session_record(item) for item in result.scalars().all()]


def _to_user_record(model: UserModel) -> UserRecord:
    return UserRecord(
        id=model.id,
        email=model.email,
        display_name=model.display_name,
        password_hash=model.password_hash,
        created_at=ensure_utc(model.created_at),
        updated_at=ensure_utc(model.updated_at),
    )


def _to_session_record(model: AuthSessionModel) -> AuthSessionRecord:
    return AuthSessionRecord(
        id=model.id,
        owner_user_id=model.owner_user_id,
        token_hash=model.token_hash,
        created_at=ensure_utc(model.created_at),
        last_seen_at=ensure_utc(model.last_seen_at),
        expires_at=ensure_utc(model.expires_at),
        revoked_at=optional_utc(model.revoked_at),
    )
