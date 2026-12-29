"""Race-safe owner-scoped user feedback repository with batch lookup."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol, cast
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from workbench.storage.models import UserFeedbackModel, ensure_utc

FeedbackTargetType = Literal["message", "citation", "workflow_step", "report"]
FeedbackRating = Literal["up", "down"]
SUPPORTED_TARGET_TYPES = frozenset({"message", "citation", "workflow_step", "report"})
SUPPORTED_RATINGS = frozenset({"up", "down"})


@dataclass(frozen=True, slots=True)
class UserFeedbackRecord:
    id: str
    owner_user_id: str
    target_type: FeedbackTargetType
    target_id: str
    rating: FeedbackRating
    issue_type: str | None
    comment: str | None
    correction: str | None
    created_at: datetime
    updated_at: datetime


class UserFeedbackRepository(Protocol):
    async def upsert(
        self,
        *,
        owner_user_id: str,
        target_type: FeedbackTargetType,
        target_id: str,
        rating: FeedbackRating,
        issue_type: str | None,
        comment: str | None,
        correction: str | None,
        now: datetime,
    ) -> UserFeedbackRecord: ...

    async def list_for_targets(
        self,
        *,
        owner_user_id: str,
        target_type: FeedbackTargetType | None = None,
        target_ids: Sequence[str] | None = None,
        limit: int = 200,
    ) -> list[UserFeedbackRecord]: ...

    async def delete(self, *, owner_user_id: str, feedback_id: str) -> bool: ...


class SqlAlchemyUserFeedbackRepository:
    """SQLAlchemy feedback repository handling concurrent upserts cleanly."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def upsert(
        self,
        *,
        owner_user_id: str,
        target_type: FeedbackTargetType,
        target_id: str,
        rating: FeedbackRating,
        issue_type: str | None,
        comment: str | None,
        correction: str | None,
        now: datetime,
    ) -> UserFeedbackRecord:
        for _ in range(3):
            async with self._session_factory() as session:
                existing_stmt = sa.select(UserFeedbackModel).where(
                    UserFeedbackModel.owner_user_id == owner_user_id,
                    UserFeedbackModel.target_type == target_type,
                    UserFeedbackModel.target_id == target_id,
                )
                row = (await session.execute(existing_stmt)).scalar_one_or_none()
                if row is not None:
                    row.rating = rating
                    row.issue_type = issue_type
                    row.comment = comment
                    row.correction = correction
                    row.updated_at = now
                    await session.commit()
                    return _to_record(row)

                model = UserFeedbackModel(
                    id=f"fbk_{uuid4().hex}",
                    owner_user_id=owner_user_id,
                    target_type=target_type,
                    target_id=target_id,
                    rating=rating,
                    issue_type=issue_type,
                    comment=comment,
                    correction=correction,
                    created_at=now,
                    updated_at=now,
                )
                session.add(model)
                try:
                    await session.commit()
                    return _to_record(model)
                except IntegrityError:
                    await session.rollback()
        raise RuntimeError("Failed to upsert feedback after concurrent conflict retries.")

    async def list_for_targets(
        self,
        *,
        owner_user_id: str,
        target_type: FeedbackTargetType | None = None,
        target_ids: Sequence[str] | None = None,
        limit: int = 200,
    ) -> list[UserFeedbackRecord]:
        filters: list[Any] = [UserFeedbackModel.owner_user_id == owner_user_id]
        if target_type is not None:
            filters.append(UserFeedbackModel.target_type == target_type)
        if target_ids is not None:
            unique_ids = list(dict.fromkeys(target_ids))
            if not unique_ids:
                return []
            filters.append(UserFeedbackModel.target_id.in_(unique_ids))

        stmt = (
            sa.select(UserFeedbackModel)
            .where(*filters)
            .order_by(UserFeedbackModel.updated_at.desc())
            .limit(limit)
        )
        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).scalars().all()
            return [_to_record(row) for row in rows]

    async def delete(self, *, owner_user_id: str, feedback_id: str) -> bool:
        stmt = sa.delete(UserFeedbackModel).where(
            UserFeedbackModel.id == feedback_id,
            UserFeedbackModel.owner_user_id == owner_user_id,
        )
        async with self._session_factory() as session:
            result = cast(CursorResult[Any], await session.execute(stmt))
            await session.commit()
            return int(result.rowcount or 0) > 0


def _to_record(model: UserFeedbackModel) -> UserFeedbackRecord:
    raw_type = model.target_type
    target_type: FeedbackTargetType = (
        raw_type if raw_type in SUPPORTED_TARGET_TYPES else "message"
    )  # type: ignore[assignment]
    raw_rating = model.rating
    rating: FeedbackRating = "down" if raw_rating == "down" else "up"
    return UserFeedbackRecord(
        id=model.id,
        owner_user_id=model.owner_user_id,
        target_type=target_type,
        target_id=model.target_id,
        rating=rating,
        issue_type=model.issue_type,
        comment=model.comment,
        correction=model.correction,
        created_at=ensure_utc(model.created_at),
        updated_at=ensure_utc(model.updated_at),
    )
