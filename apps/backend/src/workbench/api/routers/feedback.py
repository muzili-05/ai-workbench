"""Owner-scoped structured user feedback endpoints with batch lookup."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from workbench.api.container import AppContainer
from workbench.api.dependencies import get_container, get_current_user
from workbench.api.responses import success_response
from workbench.auth.repository import UserRecord
from workbench.feedback.repository import UserFeedbackRecord

router = APIRouter(tags=["feedback"])


class UpsertFeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    targetType: str = Field(min_length=1, max_length=32)
    targetId: str = Field(min_length=1, max_length=128)
    rating: str = Field(min_length=1, max_length=16)
    issueType: str | None = Field(default=None, max_length=64)
    comment: str | None = Field(default=None, max_length=2000)
    correction: str | None = Field(default=None, max_length=4000)


class BatchFeedbackQueryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    targetType: str | None = Field(default=None, max_length=32)
    targetIds: list[str] = Field(min_length=1, max_length=200)


@router.get("/feedback")
async def list_feedback(
    request: Request,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
    target_type: Annotated[str | None, Query(alias="targetType", max_length=32)] = None,
    target_id: Annotated[str | None, Query(alias="targetId", max_length=128)] = None,
    target_ids: Annotated[list[str] | None, Query(alias="targetIds")] = None,
) -> object:
    combined_ids: list[str] | None = None
    if target_id is not None or target_ids is not None:
        combined_ids = []
        if target_id is not None:
            combined_ids.append(target_id)
        if target_ids is not None:
            for item in target_ids:
                combined_ids.extend(part.strip() for part in item.split(",") if part.strip())

    items = await container.feedback_service.query_feedback(
        owner_user_id=user.id,
        target_type=target_type,
        target_ids=combined_ids,
    )
    return success_response(request, {"items": [_feedback_payload(item) for item in items]})


@router.post("/feedback:batch-query")
async def batch_query_feedback(
    request: Request,
    body: BatchFeedbackQueryRequest,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    items = await container.feedback_service.query_feedback(
        owner_user_id=user.id,
        target_type=body.targetType,
        target_ids=body.targetIds,
    )
    return success_response(request, {"items": [_feedback_payload(item) for item in items]})


@router.put("/feedback")
async def upsert_feedback(
    request: Request,
    body: UpsertFeedbackRequest,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    record = await container.feedback_service.upsert_feedback(
        owner_user_id=user.id,
        target_type=body.targetType,
        target_id=body.targetId,
        rating=body.rating,
        issue_type=body.issueType,
        comment=body.comment,
        correction=body.correction,
    )
    return success_response(request, _feedback_payload(record))


@router.delete("/feedback/{feedback_id}")
async def delete_feedback(
    request: Request,
    feedback_id: str,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    await container.feedback_service.delete_feedback(
        owner_user_id=user.id,
        feedback_id=feedback_id,
    )
    return success_response(request, {"deleted": True, "feedbackId": feedback_id})


def _feedback_payload(record: UserFeedbackRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "targetType": record.target_type,
        "targetId": record.target_id,
        "rating": record.rating,
        "issueType": record.issue_type,
        "comment": record.comment,
        "correction": record.correction,
        "createdAt": record.created_at.isoformat(),
        "updatedAt": record.updated_at.isoformat(),
    }
