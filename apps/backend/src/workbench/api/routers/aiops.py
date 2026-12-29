"""Optional pluggable AIOps alerts, diagnostics, streaming, and case promotion endpoints."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from workbench.api.container import AppContainer
from workbench.api.dependencies import get_container, get_current_user
from workbench.api.responses import paginated_payload, success_response
from workbench.api.routers.jobs import serialize_job
from workbench.api.routers.knowledge import serialize_document
from workbench.api.routers.workflows import (
    build_workflow_stream_response,
    serialize_workflow_detail,
    serialize_workflow_report,
    serialize_workflow_run,
)
from workbench.auth.repository import UserRecord

router = APIRouter(prefix="/aiops", tags=["aiops"])


class CreateDiagnosisRequest(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    service_name: str | None = Field(default=None, alias="serviceName", max_length=120)
    symptoms: str | None = Field(default=None, max_length=4000)
    alert: dict[str, Any] | None = None

    model_config = {"populate_by_name": True}


class SaveToKnowledgeRequest(BaseModel):
    knowledge_base_id: str | None = Field(default=None, alias="knowledgeBaseId", max_length=64)

    model_config = {"populate_by_name": True}


@router.get("/alerts/active")
async def list_active_alerts(
    request: Request,
    _user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    result = await container.aiops_service.list_active_alerts()
    return success_response(
        request,
        {
            "alerts": [alert.to_payload() for alert in result.alerts],
            "warnings": list(result.warnings),
        },
    )


@router.get("/diagnostics")
async def list_diagnostics(
    request: Request,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
    status: Annotated[str | None, Query(max_length=32)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> object:
    items, total = await container.aiops_service.list_diagnoses(
        owner_user_id=user.id,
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


@router.post("/diagnostics")
async def create_diagnosis(
    request: Request,
    body: CreateDiagnosisRequest,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    run, job = await container.aiops_service.start_diagnosis(
        owner_user_id=user.id,
        title=body.title,
        alert=body.alert,
        symptoms=body.symptoms,
        service_name=body.service_name,
    )
    return success_response(
        request,
        {"run": serialize_workflow_run(run), "job": serialize_job(job)},
        status_code=202,
    )


@router.get("/diagnostics/{run_id}:stream")
async def stream_diagnosis(
    request: Request,
    run_id: str,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
    after_sequence: Annotated[int | None, Query(alias="afterSequence", ge=0)] = None,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
) -> StreamingResponse:
    detail = await container.aiops_service.get_diagnosis_detail(
        owner_user_id=user.id,
        run_id=run_id,
    )
    return build_workflow_stream_response(
        request=request,
        container=container,
        user=user,
        run=detail.run,
        after_sequence=after_sequence,
        last_event_id=last_event_id,
    )


@router.post("/diagnostics/{run_id}:cancel")
async def cancel_diagnosis(
    request: Request,
    run_id: str,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    run = await container.aiops_service.cancel_diagnosis(
        owner_user_id=user.id,
        run_id=run_id,
    )
    return success_response(request, serialize_workflow_run(run))


@router.post("/diagnostics/{run_id}:save-to-knowledge")
async def save_diagnosis_to_knowledge(
    request: Request,
    run_id: str,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
    body: SaveToKnowledgeRequest | None = None,
) -> object:
    report, upload = await container.aiops_service.save_diagnosis_to_knowledge(
        owner_user_id=user.id,
        run_id=run_id,
        knowledge_base_id=body.knowledge_base_id if body is not None else None,
    )
    return success_response(
        request,
        {
            "report": serialize_workflow_report(report),
            "document": serialize_document(upload.document),
            "job": serialize_job(upload.job) if upload.job is not None else None,
        },
        status_code=201,
    )


@router.get("/diagnostics/{run_id}")
async def get_diagnosis_detail(
    request: Request,
    run_id: str,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    detail = await container.aiops_service.get_diagnosis_detail(
        owner_user_id=user.id,
        run_id=run_id,
    )
    return success_response(request, serialize_workflow_detail(detail))
