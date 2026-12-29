"""Tests for Alembic migrations, SQLite PRAGMAs (WAL/FK/busy_timeout), and UnitOfWork."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import sqlalchemy as sa

from tests.conftest import run_alembic_downgrade, run_alembic_upgrade
from workbench.storage.database import UnitOfWork, create_async_db_engine, create_session_factory
from workbench.storage.models import AuthSessionModel, UserModel


async def test_alembic_upgrade_downgrade_and_sqlite_pragmas(tmp_path: Path) -> None:
    db_file = tmp_path / "migration_check.sqlite3"
    run_alembic_upgrade(db_file)
    run_alembic_downgrade(db_file)
    run_alembic_upgrade(db_file)

    engine = create_async_db_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    try:
        async with engine.connect() as conn:
            fk = (await conn.execute(sa.text("PRAGMA foreign_keys"))).scalar_one()
            journal = (await conn.execute(sa.text("PRAGMA journal_mode"))).scalar_one()
            busy = (await conn.execute(sa.text("PRAGMA busy_timeout"))).scalar_one()
            assert int(fk) == 1
            assert str(journal).lower() == "wal"
            assert int(busy) >= 5000
    finally:
        await engine.dispose()


async def test_sqlite_foreign_key_cascade_and_unit_of_work_atomicity(
    migrated_db_path: Path,
) -> None:
    engine = create_async_db_engine(f"sqlite+aiosqlite:///{migrated_db_path.as_posix()}")
    session_factory = create_session_factory(engine)
    uow = UnitOfWork(session_factory)
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    try:
        # 1. Rollback atomicity: exception mid-transaction persists neither user nor session.
        with pytest.raises(RuntimeError, match="force rollback"):
            async with uow.transaction() as session:
                session.add(
                    UserModel(
                        id="usr_rb",
                        email="rollback@example.com",
                        display_name="Rollback",
                        password_hash="hash",
                        created_at=now,
                        updated_at=now,
                    )
                )
                await session.flush()
                raise RuntimeError("force rollback")

        async with session_factory() as verify_session:
            assert await verify_session.get(UserModel, "usr_rb") is None

        # 2. Commit + ON DELETE CASCADE enforcement via PRAGMA foreign_keys=ON.
        async with uow.transaction() as session:
            session.add(
                UserModel(
                    id="usr_cascade",
                    email="cascade@example.com",
                    display_name="Cascade",
                    password_hash="hash",
                    created_at=now,
                    updated_at=now,
                )
            )
            await session.flush()
            session.add(
                AuthSessionModel(
                    id="ses_cascade",
                    owner_user_id="usr_cascade",
                    token_hash="tok_hash_cascade",
                    created_at=now,
                    last_seen_at=now,
                    expires_at=now + timedelta(hours=1),
                    revoked_at=None,
                )
            )

        async with uow.transaction() as session:
            await session.execute(sa.delete(UserModel).where(UserModel.id == "usr_cascade"))

        async with session_factory() as verify_session:
            assert await verify_session.get(AuthSessionModel, "ses_cascade") is None
    finally:
        await engine.dispose()
