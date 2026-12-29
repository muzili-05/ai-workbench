"""Owner-scoped MCP connection repository."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol, cast
from urllib.parse import urlsplit

import sqlalchemy as sa
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from workbench.errors import AppError
from workbench.mcp.client import McpTransportKind
from workbench.storage.models import McpConnectionModel, ensure_utc, optional_utc


@dataclass(frozen=True, slots=True)
class McpConnectionRecord:
    id: str
    owner_user_id: str
    name: str
    transport: McpTransportKind
    url: str
    headers: dict[str, str]
    enabled: bool
    timeout_seconds: int
    retries: int
    last_check_ok: bool | None
    last_check_error: str | None
    last_check_at: datetime | None
    discovered_tools: list[dict[str, Any]]
    created_at: datetime
    updated_at: datetime


class McpConnectionRepository(Protocol):
    async def list_for_owner(
        self,
        *,
        owner_user_id: str,
        enabled_only: bool = False,
    ) -> list[McpConnectionRecord]: ...

    async def get(
        self,
        *,
        owner_user_id: str,
        connection_id: str,
    ) -> McpConnectionRecord | None: ...

    async def create(
        self,
        *,
        connection_id: str,
        owner_user_id: str,
        name: str,
        transport: McpTransportKind,
        url: str,
        headers: Mapping[str, str],
        enabled: bool,
        timeout_seconds: int,
        retries: int,
        now: datetime,
    ) -> McpConnectionRecord: ...

    async def update(
        self,
        *,
        owner_user_id: str,
        connection_id: str,
        name: str,
        transport: McpTransportKind,
        url: str,
        headers: Mapping[str, str] | None,
        enabled: bool,
        timeout_seconds: int,
        retries: int,
        now: datetime,
    ) -> McpConnectionRecord | None: ...

    async def save_check_result(
        self,
        *,
        owner_user_id: str,
        connection_id: str,
        ok: bool,
        error: str | None,
        discovered_tools: Sequence[Mapping[str, Any]],
        checked_at: datetime,
    ) -> McpConnectionRecord | None: ...

    async def delete(self, *, owner_user_id: str, connection_id: str) -> bool: ...


class SqlAlchemyMcpConnectionRepository:
    """SQLAlchemy-backed owner-scoped MCP connection storage."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def list_for_owner(
        self,
        *,
        owner_user_id: str,
        enabled_only: bool = False,
    ) -> list[McpConnectionRecord]:
        filters = [McpConnectionModel.owner_user_id == owner_user_id]
        if enabled_only:
            filters.append(McpConnectionModel.enabled.is_(True))
        stmt = (
            sa.select(McpConnectionModel)
            .where(*filters)
            .order_by(McpConnectionModel.created_at.asc())
        )
        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).scalars().all()
            return [_to_record(row) for row in rows]

    async def get(
        self,
        *,
        owner_user_id: str,
        connection_id: str,
    ) -> McpConnectionRecord | None:
        stmt = sa.select(McpConnectionModel).where(
            McpConnectionModel.id == connection_id,
            McpConnectionModel.owner_user_id == owner_user_id,
        )
        async with self._session_factory() as session:
            row = (await session.execute(stmt)).scalar_one_or_none()
            return _to_record(row) if row is not None else None

    async def create(
        self,
        *,
        connection_id: str,
        owner_user_id: str,
        name: str,
        transport: McpTransportKind,
        url: str,
        headers: Mapping[str, str],
        enabled: bool,
        timeout_seconds: int,
        retries: int,
        now: datetime,
    ) -> McpConnectionRecord:
        model = McpConnectionModel(
            id=connection_id,
            owner_user_id=owner_user_id,
            name=name,
            transport=transport,
            url=url,
            headers_json=dict(headers),
            enabled=enabled,
            timeout_seconds=timeout_seconds,
            retries=retries,
            last_check_ok=None,
            last_check_error=None,
            last_check_at=None,
            discovered_tools_json=[],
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
                    f"An MCP connection named '{name}' already exists.",
                ) from exc
        return _to_record(model)

    async def update(
        self,
        *,
        owner_user_id: str,
        connection_id: str,
        name: str,
        transport: McpTransportKind,
        url: str,
        headers: Mapping[str, str] | None,
        enabled: bool,
        timeout_seconds: int,
        retries: int,
        now: datetime,
    ) -> McpConnectionRecord | None:
        async with self._session_factory() as session:
            stmt = sa.select(McpConnectionModel).where(
                McpConnectionModel.id == connection_id,
                McpConnectionModel.owner_user_id == owner_user_id,
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                return None
            origin_changed = _url_origin(row.url) != _url_origin(url)
            endpoint_changed = row.url != url or row.transport != transport
            row.name = name
            row.transport = transport
            row.url = url
            if headers is not None:
                row.headers_json = dict(headers)
            elif origin_changed:
                # Never carry existing authentication secrets across origins.
                row.headers_json = {}
            if endpoint_changed:
                row.last_check_ok = None
                row.last_check_error = None
                row.last_check_at = None
                row.discovered_tools_json = []
            row.enabled = enabled
            row.timeout_seconds = timeout_seconds
            row.retries = retries
            row.updated_at = now
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise AppError(
                    "BUSINESS_CONFLICT",
                    f"An MCP connection named '{name}' already exists.",
                ) from exc
            return _to_record(row)

    async def save_check_result(
        self,
        *,
        owner_user_id: str,
        connection_id: str,
        ok: bool,
        error: str | None,
        discovered_tools: Sequence[Mapping[str, Any]],
        checked_at: datetime,
    ) -> McpConnectionRecord | None:
        async with self._session_factory() as session:
            stmt = sa.select(McpConnectionModel).where(
                McpConnectionModel.id == connection_id,
                McpConnectionModel.owner_user_id == owner_user_id,
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                return None
            row.last_check_ok = ok
            row.last_check_error = error[:500] if error is not None else None
            row.last_check_at = checked_at
            row.discovered_tools_json = [dict(item) for item in discovered_tools]
            row.updated_at = checked_at
            await session.commit()
            return _to_record(row)

    async def delete(self, *, owner_user_id: str, connection_id: str) -> bool:
        stmt = sa.delete(McpConnectionModel).where(
            McpConnectionModel.id == connection_id,
            McpConnectionModel.owner_user_id == owner_user_id,
        )
        async with self._session_factory() as session:
            result = cast(CursorResult[Any], await session.execute(stmt))
            await session.commit()
            return int(result.rowcount or 0) > 0


def _url_origin(url: str) -> tuple[str, str, int]:
    parsed = urlsplit(url.strip())
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port or (443 if scheme == "https" else 80)
    return (scheme, host, port)


def _to_record(model: McpConnectionModel) -> McpConnectionRecord:
    transport_val = model.transport
    transport: McpTransportKind = (
        "streamable_http" if transport_val == "streamable_http" else "sse"
    )
    return McpConnectionRecord(
        id=model.id,
        owner_user_id=model.owner_user_id,
        name=model.name,
        transport=transport,
        url=model.url,
        headers=dict(model.headers_json),
        enabled=bool(model.enabled),
        timeout_seconds=int(model.timeout_seconds),
        retries=int(model.retries),
        last_check_ok=model.last_check_ok,
        last_check_error=model.last_check_error,
        last_check_at=optional_utc(model.last_check_at),
        discovered_tools=[dict(item) for item in model.discovered_tools_json],
        created_at=ensure_utc(model.created_at),
        updated_at=ensure_utc(model.updated_at),
    )
