"""Async SQLAlchemy engine factory (SQLite WAL/FK/busy_timeout + PG pool ready) and UnitOfWork."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)


def create_async_db_engine(
    database_url: str,
    *,
    echo: bool = False,
    pool_size: int = 10,
    max_overflow: int = 20,
    busy_timeout_ms: int = 10_000,
) -> AsyncEngine:
    """Create an AsyncEngine with safe SQLite PRAGMAs or PostgreSQL pool defaults."""
    is_sqlite = database_url.startswith("sqlite")
    if is_sqlite:
        _ensure_sqlite_parent_dir(database_url)
        engine = create_async_engine(
            database_url,
            echo=echo,
            connect_args={"timeout": busy_timeout_ms / 1000.0},
        )
        _install_sqlite_pragmas(
            engine,
            is_memory=":memory:" in database_url,
            busy_timeout_ms=busy_timeout_ms,
        )
        return engine

    return create_async_engine(
        database_url,
        echo=echo,
        pool_pre_ping=True,
        pool_size=pool_size,
        max_overflow=max_overflow,
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Create an async session factory with expire_on_commit disabled."""
    return async_sessionmaker(engine, expire_on_commit=False)


class UnitOfWork:
    """Explicit transaction boundary allowing multiple repositories to share one AsyncSession."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    @asynccontextmanager
    async def transaction(self) -> AsyncGenerator[AsyncSession, None]:
        async with self._session_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise


def _install_sqlite_pragmas(
    engine: AsyncEngine,
    *,
    is_memory: bool,
    busy_timeout_ms: int,
) -> None:
    @event.listens_for(engine.sync_engine, "connect")
    def _configure_sqlite_connection(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
            if not is_memory:
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA synchronous=NORMAL")
        finally:
            cursor.close()


def _ensure_sqlite_parent_dir(database_url: str) -> None:
    if ":memory:" in database_url:
        return
    prefix = "sqlite+aiosqlite:///"
    if database_url.startswith(prefix):
        raw = database_url.removeprefix(prefix)
        path = Path(raw)
        if not path.is_absolute():
            path = Path.cwd() / path
        path.parent.mkdir(parents=True, exist_ok=True)
