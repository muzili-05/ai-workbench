"""Owner-scoped generic LangGraph workflow execution, inspection, SSE stream, and resume routes."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from workbench.api.container import AppContainer
from workbench.api.dependencies import get_container, get_current_user
from workbench.api.responses import paginated_payload, success_response
from workbench.api.routers.jobs import serialize_job
from workbench.auth.repository import UserRecord
from workbench.workflows.engine import WorkflowRunDetail
from workbench.workflows.repository import (
    WorkflowEvidenceRecord,
    WorkflowReportRecord,
    WorkflowRunRecord,
    WorkflowStepRecord,
)

router = APIRouter(prefix="/workflows", tags=["workflows"])


class ResumeWorkflowRequest(BaseModel):
    resume_value: Any = Field(alias="resumeValue")

    model_config = {"populate_by_name": True}


@router.get("/runs")
async def list_workflow_runs(
    request: Request,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
    domain_id: Annotated[str | None, Query(alias="domainId", max_length=64)] = None,
    workflow_type: Annotated[str | None, Query(alias="workflowType", max_length=80)] = None,
    status: Annotated[str | None, Query(max_length=32)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> object:
    items, total = await container.workflow_engine.list_runs(
        owner_user_id=user.id,
        domain_id=domain_id,
        workflow_type=workflow_type,
        status=status,
        limit=limit,
        offset=offset,
    )
    return success_response(
        request,
        paginated_payload(
            items=[serialize_workflow_run(item) for item in items],
            total=total,
            limit=limit,
            offset=offset,
        ),
    )


@router.get("/runs/{run_id}:stream")
async def stream_workflow_run(
    request: Request,
    run_id: str,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
    after_sequence: Annotated[int | None, Query(alias="afterSequence", ge=0)] = None,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
) -> StreamingResponse:
    run = await container.workflow_engine.get_run(owner_user_id=user.id, run_id=run_id)
    return build_workflow_stream_response(
        request=request,
        container=container,
        user=user,
        run=run,
        after_sequence=after_sequence,
        last_event_id=last_event_id,
    )


@router.post("/runs/{run_id}:resume")
async def resume_workflow_run(
    request: Request,
    run_id: str,
    body: ResumeWorkflowRequest,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    run, job = await container.workflow_engine.resume_run(
        owner_user_id=user.id,
        run_id=run_id,
        resume_value=body.resume_value,
    )
    return success_response(
        request,
        {"run": serialize_workflow_run(run), "job": serialize_job(job)},
        status_code=202,
    )


@router.post("/runs/{run_id}:cancel")
async def cancel_workflow_run(
    request: Request,
    run_id: str,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    run = await container.workflow_engine.cancel_run(owner_user_id=user.id, run_id=run_id)
    return success_response(request, serialize_workflow_run(run))


@router.get("/runs/{run_id}")
async def get_workflow_run(
    request: Request,
    run_id: str,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    detail = await container.workflow_engine.get_run_detail(owner_user_id=user.id, run_id=run_id)
    return success_response(request, serialize_workflow_detail(detail))


def build_workflow_stream_response(
    *,
    request: Request,
    container: AppContainer,
    user: UserRecord,
    run: WorkflowRunRecord,
    after_sequence: int | None,
    last_event_id: str | None,
) -> StreamingResponse:
    start_sequence = _resolve_after_sequence(after_sequence, last_event_id)
    job_id = run.job_id

    async def event_generator() -> AsyncIterator[str]:
        if job_id is None:
            envelope = {
                "id": f"wf_{run.id}_status",
                "sequence": 1,
                "type": "job.status",
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "data": {"runId": run.id, "status": run.status},
            }
            yield (
                "id: 1\n"
                "event: job.status\n"
                f"data: {json.dumps(envelope, ensure_ascii=False)}\n\n"
            )
            return

        async for event in container.job_runtime.subscribe_events(
            owner_user_id=user.id,
            job_id=job_id,
            after_sequence=start_sequence,
        ):
            if await request.is_disconnected():
                return
            if event is None:
                envelope = {
                    "id": f"hb_{run.id}",
                    "sequence": 0,
                    "type": "heartbeat",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "data": {"runId": run.id, "jobId": job_id},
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


def _resolve_after_sequence(after_sequence: int | None, last_event_id: str | None) -> int:
    if after_sequence is not None:
        return after_sequence
    if last_event_id is not None and last_event_id.strip().isdigit():
        return int(last_event_id.strip())
    return 0


def serialize_workflow_run(run: WorkflowRunRecord) -> dict[str, Any]:
    return {
        "id": run.id,
        "ownerUserId": run.owner_user_id,
        "domainId": run.domain_id,
        "workflowType": run.workflow_type,
        "threadId": run.thread_id,
        "jobId": run.job_id,
        "status": run.status,
        "title": run.title,
        "input": dict(run.input),
        "plan": [dict(step) for step in run.plan],
        "interruptPayload": (
            dict(run.interrupt_payload) if run.interrupt_payload is not None else None
        ),
        "output": dict(run.output) if run.output is not None else None,
        "errorMessage": run.error_message,
        "createdAt": run.created_at.isoformat(),
        "updatedAt": run.updated_at.isoformat(),
        "startedAt": run.started_at.isoformat() if run.started_at is not None else None,
        "finishedAt": run.finished_at.isoformat() if run.finished_at is not None else None,
    }


def serialize_workflow_step(step: WorkflowStepRecord) -> dict[str, Any]:
    return {
        "id": step.id,
        "runId": step.run_id,
        "stepIndex": step.step_index,
        "nodeName": step.node_name,
        "title": step.title,
        "status": step.status,
        "toolName": step.tool_name,
        "input": dict(step.input),
        "output": dict(step.output),
        "latencyMs": step.latency_ms,
        "createdAt": step.created_at.isoformat(),
        "finishedAt": step.finished_at.isoformat() if step.finished_at is not None else None,
    }


def serialize_workflow_evidence(evidence: WorkflowEvidenceRecord) -> dict[str, Any]:
    return {
        "id": evidence.id,
        "runId": evidence.run_id,
        "stepId": evidence.step_id,
        "sourceType": evidence.source_type,
        "title": evidence.title,
        "summary": evidence.summary,
        "payload": dict(evidence.payload),
        "createdAt": evidence.created_at.isoformat(),
    }


def serialize_workflow_report(report: WorkflowReportRecord) -> dict[str, Any]:
    return {
        "id": report.id,
        "runId": report.run_id,
        "title": report.title,
        "markdownContent": report.markdown_content,
        "structured": dict(report.structured),
        "savedDocumentId": report.saved_document_id,
        "createdAt": report.created_at.isoformat(),
        "updatedAt": report.updated_at.isoformat(),
    }


def serialize_workflow_detail(detail: WorkflowRunDetail) -> dict[str, Any]:
    return {
        "run": serialize_workflow_run(detail.run),
        "steps": [serialize_workflow_step(step) for step in detail.steps],
        "evidence": [serialize_workflow_evidence(item) for item in detail.evidence],
        "report": serialize_workflow_report(detail.report) if detail.report is not None else None,
    }
