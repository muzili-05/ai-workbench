"""User feedback service with input validation and batch query support."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime

from workbench.errors import AppError
from workbench.feedback.repository import (
    SUPPORTED_RATINGS,
    SUPPORTED_TARGET_TYPES,
    FeedbackRating,
    FeedbackTargetType,
    UserFeedbackRecord,
    UserFeedbackRepository,
)
from workbench.storage.models import utc_now


class UserFeedbackService:
    def __init__(
        self,
        repository: UserFeedbackRepository,
        *,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._repo = repository
        self._clock = clock

    async def upsert_feedback(
        self,
        *,
        owner_user_id: str,
        target_type: str,
        target_id: str,
        rating: str,
        issue_type: str | None = None,
        comment: str | None = None,
        correction: str | None = None,
    ) -> UserFeedbackRecord:
        validated_type = _validate_target_type(target_type)
        validated_rating = _validate_rating(rating)
        clean_target_id = target_id.strip()
        if not clean_target_id or len(clean_target_id) > 128:
            raise AppError("VALIDATION_INVALID_ARGUMENT", "targetId must be 1-128 characters.")
        clean_issue = issue_type.strip()[:64] if issue_type and issue_type.strip() else None
        clean_comment = comment.strip()[:2000] if comment and comment.strip() else None
        clean_correction = correction.strip()[:4000] if correction and correction.strip() else None

        return await self._repo.upsert(
            owner_user_id=owner_user_id,
            target_type=validated_type,
            target_id=clean_target_id,
            rating=validated_rating,
            issue_type=clean_issue,
            comment=clean_comment,
            correction=clean_correction,
            now=self._clock(),
        )

    async def query_feedback(
        self,
        *,
        owner_user_id: str,
        target_type: str | None = None,
        target_ids: Sequence[str] | None = None,
    ) -> list[UserFeedbackRecord]:
        validated_type = _validate_target_type(target_type) if target_type is not None else None
        cleaned_ids: list[str] | None = None
        if target_ids is not None:
            cleaned_ids = [item.strip() for item in target_ids if item.strip()][:200]
        return await self._repo.list_for_targets(
            owner_user_id=owner_user_id,
            target_type=validated_type,
            target_ids=cleaned_ids,
        )

    async def delete_feedback(self, *, owner_user_id: str, feedback_id: str) -> bool:
        deleted = await self._repo.delete(owner_user_id=owner_user_id, feedback_id=feedback_id)
        if not deleted:
            raise AppError("RESOURCE_NOT_FOUND", "Feedback entry not found.")
        return True


def _validate_target_type(raw: str) -> FeedbackTargetType:
    cleaned = raw.strip()
    if cleaned not in SUPPORTED_TARGET_TYPES:
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            "targetType must be message, citation, workflow_step, or report.",
        )
    return cleaned  # type: ignore[return-value]


def _validate_rating(raw: str) -> FeedbackRating:
    cleaned = raw.strip().lower()
    if cleaned not in SUPPORTED_RATINGS:
        raise AppError("VALIDATION_INVALID_ARGUMENT", "rating must be 'up' or 'down'.")
    return "down" if cleaned == "down" else "up"
