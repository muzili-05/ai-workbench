"""Owner-scoped Chat sessions, chunk-wise SSE streaming, prompts, skills, and tool audits."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from typing import Annotated, Any
from uuid import uuid4

from fastapi import APIRouter, Depends, File, Query, Request, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from workbench.api.container import AppContainer
from workbench.api.dependencies import get_container, get_current_user, rate_limit
from workbench.api.responses import paginated_payload, success_response
from workbench.auth.repository import UserRecord
from workbench.chat.memory import MemoryStateSnapshot
from workbench.chat.repository import (
    ChatMessageRecord,
    ChatPromptRecord,
    ChatSessionRecord,
    ChatSkillRecord,
    ToolCallAuditRecord,
)
from workbench.errors import AppError

router = APIRouter(tags=["chat"])
_SKILL_READ_CHUNK_BYTES = 16 * 1024


class CreateSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, max_length=200)
    domainId: str = Field(default="core", min_length=1, max_length=64)
    memoryMode: str = Field(default="auto_70", max_length=32)
    systemPromptId: str | None = Field(default=None, max_length=64)
    skillIds: list[str] = Field(default_factory=list, max_length=50)


class UpdateSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, max_length=200)
    memoryMode: str | None = Field(default=None, max_length=32)
    systemPromptId: str | None = Field(default=None, max_length=64)
    clearSystemPrompt: bool = False
    skillIds: list[str] | None = Field(default=None, max_length=50)


class SendMessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1, max_length=32_000)


class PromptBodyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=120)
    content: str = Field(min_length=1, max_length=12_000)
    isDefault: bool = False


@router.get("/chat/sessions")
async def list_chat_sessions(
    request: Request,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> object:
    items, total = await container.chat_service.list_sessions(
        owner_user_id=user.id,
        limit=limit,
        offset=offset,
    )
    return success_response(
        request,
        paginated_payload(
            items=[_session_payload(item) for item in items],
            total=total,
            limit=limit,
            offset=offset,
        ),
    )


@router.post("/chat/sessions")
async def create_chat_session(
    request: Request,
    body: CreateSessionRequest,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    created = await container.chat_service.create_session(
        owner_user_id=user.id,
        title=body.title,
        domain_id=body.domainId,
        memory_mode=body.memoryMode,
        system_prompt_id=body.systemPromptId,
        skill_ids=body.skillIds,
    )
    return success_response(request, _session_payload(created), status_code=201)


@router.post("/chat/sessions/{session_id}:clear")
async def clear_chat_session(
    request: Request,
    session_id: str,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    cleared = await container.chat_service.clear_session(
        owner_user_id=user.id,
        session_id=session_id,
    )
    return success_response(request, {"cleared": True, "session": _session_payload(cleared)})


@router.post("/chat/sessions/{session_id}:compact")
async def compact_chat_session(
    request: Request,
    session_id: str,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    result = await container.chat_service.compact_session(
        owner_user_id=user.id,
        session_id=session_id,
    )
    return success_response(
        request,
        {
            "session": _session_payload(result.session),
            "compactedMessageCount": result.compacted_message_count,
            "usedFallback": result.used_fallback,
            "memory": _memory_payload(result.memory),
        },
    )


@router.post(
    "/chat/sessions/{session_id}/messages:stream",
    dependencies=[Depends(rate_limit("chat:stream"))],
)
async def stream_chat_message(
    request: Request,
    session_id: str,
    body: SendMessageRequest,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> StreamingResponse:
    # Validate session ownership & input upfront before opening SSE stream headers.
    await container.chat_service.get_session_with_memory(
        owner_user_id=user.id,
        session_id=session_id,
    )

    async def event_generator() -> AsyncIterator[str]:
        sequence = 0
        async for event in container.chat_service.stream_turn(
            owner_user_id=user.id,
            session_id=session_id,
            content=body.content,
            is_disconnected=request.is_disconnected,
        ):
            sequence += 1
            envelope = {
                "id": f"cev_{uuid4().hex}",
                "sequence": sequence,
                "type": event.event_type,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "data": event.payload,
            }
            yield (
                f"id: {sequence}\n"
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


@router.get("/chat/sessions/{session_id}")
async def get_chat_session(
    request: Request,
    session_id: str,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    session, messages, memory = await container.chat_service.get_session_with_memory(
        owner_user_id=user.id,
        session_id=session_id,
    )
    return success_response(
        request,
        {
            "session": _session_payload(session),
            "messages": [_message_payload(m) for m in messages],
            "memory": _memory_payload(memory),
        },
    )


@router.patch("/chat/sessions/{session_id}")
async def update_chat_session(
    request: Request,
    session_id: str,
    body: UpdateSessionRequest,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    updated = await container.chat_service.update_session(
        owner_user_id=user.id,
        session_id=session_id,
        title=body.title,
        memory_mode=body.memoryMode,
        system_prompt_id=body.systemPromptId,
        clear_system_prompt=body.clearSystemPrompt,
        skill_ids=body.skillIds,
    )
    return success_response(request, _session_payload(updated))


@router.delete("/chat/sessions/{session_id}")
async def delete_chat_session(
    request: Request,
    session_id: str,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    await container.chat_service.delete_session(owner_user_id=user.id, session_id=session_id)
    return success_response(request, {"deleted": True, "sessionId": session_id})


# ---- Prompts ----


@router.get("/chat/prompts")
async def list_chat_prompts(
    request: Request,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    items = await container.chat_service.list_prompts(owner_user_id=user.id)
    return success_response(request, {"items": [_prompt_payload(item) for item in items]})


@router.post("/chat/prompts")
async def create_chat_prompt(
    request: Request,
    body: PromptBodyRequest,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    created = await container.chat_service.create_prompt(
        owner_user_id=user.id,
        label=body.label,
        content=body.content,
        is_default=body.isDefault,
    )
    return success_response(request, _prompt_payload(created), status_code=201)


@router.put("/chat/prompts/{prompt_id}")
async def update_chat_prompt(
    request: Request,
    prompt_id: str,
    body: PromptBodyRequest,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    updated = await container.chat_service.update_prompt(
        owner_user_id=user.id,
        prompt_id=prompt_id,
        label=body.label,
        content=body.content,
        is_default=body.isDefault,
    )
    return success_response(request, _prompt_payload(updated))


@router.delete("/chat/prompts/{prompt_id}")
async def delete_chat_prompt(
    request: Request,
    prompt_id: str,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    await container.chat_service.delete_prompt(owner_user_id=user.id, prompt_id=prompt_id)
    return success_response(request, {"deleted": True, "promptId": prompt_id})


# ---- Progressive Skills ----


@router.get("/chat/skills")
async def list_chat_skills(
    request: Request,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    items = await container.chat_service.list_skills(owner_user_id=user.id)
    return success_response(request, {"items": [_skill_payload(item) for item in items]})


@router.post("/chat/skills")
async def upload_chat_skill(
    request: Request,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
    file: Annotated[UploadFile, File(...)],
) -> object:
    max_bytes = container.config.chat.max_skill_bytes
    raw_bytes = await _read_bounded_skill(file, max_bytes=max_bytes)
    created = await container.chat_service.upload_skill(
        owner_user_id=user.id,
        filename=file.filename,
        raw_bytes=raw_bytes,
    )
    return success_response(request, _skill_payload(created), status_code=201)


@router.delete("/chat/skills/{skill_id}")
async def delete_chat_skill(
    request: Request,
    skill_id: str,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    await container.chat_service.delete_skill(owner_user_id=user.id, skill_id=skill_id)
    return success_response(request, {"deleted": True, "skillId": skill_id})


# ---- Tool Call Audits ----


@router.get("/tool-audits")
async def list_tool_audits(
    request: Request,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
    session_id: Annotated[str | None, Query(alias="sessionId", max_length=64)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> object:
    items, total = await container.chat_service.list_tool_audits(
        owner_user_id=user.id,
        session_id=session_id,
        limit=limit,
        offset=offset,
    )
    return success_response(
        request,
        paginated_payload(
            items=[_audit_payload(item) for item in items],
            total=total,
            limit=limit,
            offset=offset,
        ),
    )


async def _read_bounded_skill(file: UploadFile, *, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    try:
        while True:
            piece = await file.read(_SKILL_READ_CHUNK_BYTES)
            if not piece:
                break
            total += len(piece)
            if total > max_bytes:
                raise AppError(
                    "VALIDATION_INVALID_ARGUMENT",
                    f"Skill file exceeds maximum allowed size of {max_bytes} bytes.",
                )
            chunks.append(piece)
    finally:
        await file.close()
    return b"".join(chunks)


def _session_payload(session: ChatSessionRecord) -> dict[str, Any]:
    return {
        "id": session.id,
        "title": session.title,
        "domainId": session.domain_id,
        "memoryMode": session.memory_mode,
        "contextWindowTokens": session.context_window_tokens,
        "estimatedContextTokens": session.estimated_context_tokens,
        "summarizedUntilSeq": session.summarized_until_seq,
        "systemPromptId": session.system_prompt_id,
        "skillIds": list(session.skill_ids),
        "createdAt": session.created_at.isoformat(),
        "updatedAt": session.updated_at.isoformat(),
    }


def _message_payload(msg: ChatMessageRecord) -> dict[str, Any]:
    return {
        "id": msg.id,
        "sessionId": msg.session_id,
        "sequence": msg.sequence,
        "role": msg.role,
        "content": msg.content,
        "reasoning": msg.reasoning,
        "toolCalls": msg.tool_calls,
        "citations": msg.citations,
        "tokenEstimate": msg.token_estimate,
        "createdAt": msg.created_at.isoformat(),
    }


def _memory_payload(state: MemoryStateSnapshot) -> dict[str, Any]:
    return {
        "mode": state.mode,
        "contextWindowTokens": state.context_window_tokens,
        "estimatedTokens": state.estimated_tokens,
        "occupancyRatio": state.occupancy_ratio,
        "summaryText": state.summary_text,
        "summarizedUntilSeq": state.summarized_until_seq,
        "uncompactedMessageCount": state.uncompacted_message_count,
        "canCompact": state.can_compact,
    }


def _prompt_payload(prompt: ChatPromptRecord) -> dict[str, Any]:
    return {
        "id": prompt.id,
        "label": prompt.label,
        "content": prompt.content,
        "isDefault": prompt.is_default,
        "createdAt": prompt.created_at.isoformat(),
        "updatedAt": prompt.updated_at.isoformat(),
    }


def _skill_payload(skill: ChatSkillRecord) -> dict[str, Any]:
    return {
        "id": skill.id,
        "name": skill.name,
        "filename": skill.filename,
        "description": skill.description,
        "sizeBytes": skill.size_bytes,
        "createdAt": skill.created_at.isoformat(),
        "updatedAt": skill.updated_at.isoformat(),
    }


def _audit_payload(audit: ToolCallAuditRecord) -> dict[str, Any]:
    return {
        "id": audit.id,
        "sessionId": audit.session_id,
        "jobId": audit.job_id,
        "toolName": audit.tool_name,
        "serverName": audit.server_name,
        "argumentsSummary": audit.arguments_summary,
        "resultSummary": audit.result_summary,
        "status": audit.status,
        "errorSummary": audit.error_summary,
        "latencyMs": audit.latency_ms,
        "createdAt": audit.created_at.isoformat(),
        "finishedAt": audit.finished_at.isoformat() if audit.finished_at is not None else None,
    }
