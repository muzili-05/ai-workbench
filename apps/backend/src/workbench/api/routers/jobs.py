"""Owner-scoped background job management and resumable SSE event streaming endpoints."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import StreamingResponse

from workbench.api.container import AppContainer
from workbench.api.dependencies import get_container, get_current_user
from workbench.api.responses import paginated_payload, success_response
from workbench.auth.repository import UserRecord
from workbench.errors import AppError
from workbench.jobs.repository import BackgroundJobRecord
from workbench.workflows.engine import JOB_TYPE_WORKFLOW_RUN

router = APIRouter(prefix="/jobs", tags=["jobs"])


@router.get("")
async def list_jobs(
    request: Request,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
    status: Annotated[str | None, Query(max_length=32)] = None,
    job_type: Annotated[str | None, Query(alias="jobType", max_length=80)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> object:
    items, total = await container.job_repository.list_for_owner(
        owner_user_id=user.id,
        status=status,
        job_type=job_type,
        limit=limit,
        offset=offset,
    )
    return success_response(
        request,
        paginated_payload(
            items=[serialize_job(item) for item in items],
            total=total,
            limit=limit,
            offset=offset,
        ),
    )


@router.get("/{job_id}:stream")
async def stream_job_events(
    request: Request,
    job_id: str,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
    after_sequence: Annotated[int | None, Query(alias="afterSequence", ge=0)] = None,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
) -> StreamingResponse:
    job = await container.job_repository.get(owner_user_id=user.id, job_id=job_id)
    if job is None:
        raise AppError("RESOURCE_NOT_FOUND", "Background job not found.")

    start_sequence = _resolve_after_sequence(after_sequence, last_event_id)

    async def event_generator() -> AsyncIterator[str]:
        async for event in container.job_runtime.subscribe_events(
            owner_user_id=user.id,
            job_id=job_id,
            after_sequence=start_sequence,
        ):
            if await request.is_disconnected():
                return
            if event is None:
                envelope = {
                    "id": f"hb_{job_id}",
                    "sequence": 0,
                    "type": "heartbeat",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "data": {"jobId": job_id},
                }
                yield f"event: heartbeat\ndata: {json.dumps(envelope, ensure_ascii=False)}\n\n"
                continue

            envelope = {
                "id": event.id,
                "sequence": event.sequence,
                "type": event.event_type,
                "timestamp": event.created_at.isoformat(),
                "data": event.payload,
            }
            yield (
                f"id: {event.sequence}\n"
                f"event: {event.event_type}\n"
                f"data: {json.dumps(envelope, ensure_ascii=False)}\n\n"
            )

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/{job_id}")
async def get_job(
    request: Request,
    job_id: str,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    job = await container.job_repository.get(owner_user_id=user.id, job_id=job_id)
    if job is None:
        raise AppError("RESOURCE_NOT_FOUND", "Background job not found.")
    return success_response(request, serialize_job(job))


@router.post("/{job_id}:cancel")
async def cancel_job(
    request: Request,
    job_id: str,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    existing = await container.job_repository.get(owner_user_id=user.id, job_id=job_id)
    if existing is None:
        raise AppError("RESOURCE_NOT_FOUND", "Background job not found.")
    if existing.job_type == JOB_TYPE_WORKFLOW_RUN:
        await container.workflow_engine.cancel_run(
            owner_user_id=user.id,
            run_id=existing.resource_id,
            expected_job_id=existing.id,
        )
        refreshed = await container.job_repository.get(owner_user_id=user.id, job_id=job_id)
        return success_response(request, serialize_job(refreshed or existing))
    job = await container.job_runtime.cancel(owner_user_id=user.id, job_id=job_id)
    if job is None:
        raise AppError("RESOURCE_NOT_FOUND", "Background job not found.")
    return success_response(request, serialize_job(job))


@router.post("/{job_id}:retry")
async def retry_job(
    request: Request,
    job_id: str,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    existing = await container.job_repository.get(owner_user_id=user.id, job_id=job_id)
    if existing is None:
        raise AppError("RESOURCE_NOT_FOUND", "Background job not found.")
    if existing.job_type == JOB_TYPE_WORKFLOW_RUN:
        raise AppError(
            "BUSINESS_CONFLICT",
            "Workflow jobs must be resumed or started via workflow endpoints.",
        )
    retried = await container.job_runtime.retry(owner_user_id=user.id, job_id=job_id)
    if retried is None:
        raise AppError(
            "BUSINESS_CONFLICT",
            "Only failed or cancelled jobs can be retried.",
        )
    return success_response(request, serialize_job(retried), status_code=201)


def _resolve_after_sequence(after_sequence: int | None, last_event_id: str | None) -> int:
    if after_sequence is not None:
        return after_sequence
    if last_event_id is not None and last_event_id.strip().isdigit():
        return int(last_event_id.strip())
    return 0


def serialize_job(job: BackgroundJobRecord) -> dict[str, object]:
    return {
        "id": job.id,
        "jobType": job.job_type,
        "resourceId": job.resource_id,
        "status": job.status,
        "attempt": job.attempt,
        "maxAttempts": job.max_attempts,
        "createdAt": job.created_at.isoformat(),
        "updatedAt": job.updated_at.isoformat(),
        "startedAt": job.started_at.isoformat() if job.started_at is not None else None,
        "finishedAt": job.finished_at.isoformat() if job.finished_at is not None else None,
        "nextRunAt": job.next_run_at.isoformat() if job.next_run_at is not None else None,
        "errorMessage": job.error_message,
    }
