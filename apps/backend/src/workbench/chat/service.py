"""Chunk-wise streaming Chat Agent with progressive skills, sliding memory, and governed MCP."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from time import monotonic
from typing import Any, cast
from uuid import uuid4

from workbench.chat.llm import ChatModelProvider, LlmChatError, LlmToolCall, LlmToolSpec
from workbench.chat.memory import (
    SUPPORTED_MEMORY_MODES,
    CompactableMessage,
    MemoryMode,
    MemoryStateSnapshot,
    build_compaction_prompt_with_boundary,
    build_memory_state,
    estimate_context_tokens,
    estimate_tokens,
    fallback_extractive_summary_with_boundary,
    select_messages_for_compaction,
    should_auto_compact,
)
from workbench.chat.repository import (
    ChatMessageRecord,
    ChatPromptRecord,
    ChatRepository,
    ChatSessionRecord,
    ChatSkillRecord,
    ToolCallAuditRecord,
)
from workbench.chat.skills import (
    ProgressiveSkillMeta,
    build_system_prompt,
    validate_skill_upload,
)
from workbench.config import ChatSettings
from workbench.domains.registry import DomainRegistry
from workbench.errors import AppError
from workbench.mcp.client import GovernedMcpClient, ResolvedMcpTool
from workbench.mcp.service import McpConnectionService
from workbench.observability import redact_text, redact_value
from workbench.retrieval.service import HybridRetrievalService
from workbench.storage.models import utc_now

BUILTIN_TOOL_NAMES = ("knowledge_retrieval", "get_current_time", "load_skill")
DEFAULT_SESSION_TITLE = "新对话"
DisconnectCheck = Callable[[], Awaitable[bool]]


@dataclass(frozen=True, slots=True)
class ChatStreamEvent:
    event_type: str
    payload: dict[str, Any]


@dataclass(frozen=True, slots=True)
class CompactionResult:
    session: ChatSessionRecord
    compacted_message_count: int
    used_fallback: bool
    memory: MemoryStateSnapshot


class ChatService:
    """Orchestrates persistent sessions, progressive skills, memory compaction, and streaming."""

    def __init__(
        self,
        *,
        repository: ChatRepository,
        chat_model: ChatModelProvider,
        retrieval_service: HybridRetrievalService,
        mcp_service: McpConnectionService,
        mcp_client: GovernedMcpClient,
        domain_registry: DomainRegistry,
        settings: ChatSettings,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._repo = repository
        self._model = chat_model
        self._retrieval = retrieval_service
        self._mcp_service = mcp_service
        self._mcp_client = mcp_client
        self._domains = domain_registry
        self._settings = settings
        self._clock = clock

    # ---- Sessions ----

    async def create_session(
        self,
        *,
        owner_user_id: str,
        title: str | None = None,
        domain_id: str = "core",
        memory_mode: str = "auto_70",
        system_prompt_id: str | None = None,
        skill_ids: Sequence[str] = (),
    ) -> ChatSessionRecord:
        mode = _validate_memory_mode(memory_mode)
        domain = self._domains.get(domain_id)
        if system_prompt_id is not None:
            prompt = await self._repo.get_prompt(
                owner_user_id=owner_user_id,
                prompt_id=system_prompt_id,
            )
            if prompt is None:
                raise AppError("RESOURCE_NOT_FOUND", "System prompt not found.")
        valid_skills = await self._repo.get_skills_by_ids(
            owner_user_id=owner_user_id,
            skill_ids=skill_ids,
        )
        clean_title = (title or "").strip()[:200] or DEFAULT_SESSION_TITLE
        return await self._repo.create_session(
            session_id=f"chat_{uuid4().hex}",
            owner_user_id=owner_user_id,
            title=clean_title,
            domain_id=domain.domain_id,
            memory_mode=mode,
            context_window_tokens=self._settings.default_context_window_tokens,
            system_prompt_id=system_prompt_id,
            skill_ids=[item.id for item in valid_skills],
            now=self._clock(),
        )

    async def list_sessions(
        self,
        *,
        owner_user_id: str,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[ChatSessionRecord], int]:
        return await self._repo.list_sessions(
            owner_user_id=owner_user_id,
            limit=limit,
            offset=offset,
        )

    async def get_session_with_memory(
        self,
        *,
        owner_user_id: str,
        session_id: str,
    ) -> tuple[ChatSessionRecord, list[ChatMessageRecord], MemoryStateSnapshot]:
        session = await self._require_session(owner_user_id=owner_user_id, session_id=session_id)
        messages = await self._repo.list_recent_messages(
            owner_user_id=owner_user_id,
            session_id=session_id,
            after_sequence=0,
            limit=500,
        )
        uncompacted = [
            CompactableMessage(
                sequence=m.sequence,
                role=m.role,
                content=m.content,
                token_estimate=m.token_estimate,
            )
            for m in messages
            if m.sequence > session.summarized_until_seq
        ]
        memory = build_memory_state(
            mode=session.memory_mode,
            context_window_tokens=session.context_window_tokens,
            estimated_tokens=session.estimated_context_tokens,
            summary_text=session.summary_text,
            summarized_until_seq=session.summarized_until_seq,
            uncompacted_messages=uncompacted,
            sliding_window_messages=self._settings.sliding_window_messages,
        )
        return session, messages, memory

    async def update_session(
        self,
        *,
        owner_user_id: str,
        session_id: str,
        title: str | None = None,
        memory_mode: str | None = None,
        system_prompt_id: str | None = None,
        clear_system_prompt: bool = False,
        skill_ids: Sequence[str] | None = None,
    ) -> ChatSessionRecord:
        await self._require_session(owner_user_id=owner_user_id, session_id=session_id)
        resolved_mode = _validate_memory_mode(memory_mode) if memory_mode is not None else None
        if system_prompt_id is not None and not clear_system_prompt:
            prompt = await self._repo.get_prompt(
                owner_user_id=owner_user_id,
                prompt_id=system_prompt_id,
            )
            if prompt is None:
                raise AppError("RESOURCE_NOT_FOUND", "System prompt not found.")
        validated_skill_ids: list[str] | None = None
        if skill_ids is not None:
            found_skills = await self._repo.get_skills_by_ids(
                owner_user_id=owner_user_id,
                skill_ids=skill_ids,
            )
            validated_skill_ids = [item.id for item in found_skills]

        updated = await self._repo.update_session(
            owner_user_id=owner_user_id,
            session_id=session_id,
            title=title.strip()[:200] if title is not None and title.strip() else None,
            memory_mode=resolved_mode,
            system_prompt_id=system_prompt_id,
            clear_system_prompt=clear_system_prompt,
            skill_ids=validated_skill_ids,
            now=self._clock(),
        )
        if updated is None:
            raise AppError("RESOURCE_NOT_FOUND", "Chat session not found.")
        return updated

    async def clear_session(
        self,
        *,
        owner_user_id: str,
        session_id: str,
    ) -> ChatSessionRecord:
        cleared = await self._repo.clear_session_messages(
            owner_user_id=owner_user_id,
            session_id=session_id,
            now=self._clock(),
        )
        if cleared is None:
            raise AppError("RESOURCE_NOT_FOUND", "Chat session not found.")
        return cleared

    async def delete_session(self, *, owner_user_id: str, session_id: str) -> bool:
        deleted = await self._repo.delete_session(
            owner_user_id=owner_user_id,
            session_id=session_id,
        )
        if not deleted:
            raise AppError("RESOURCE_NOT_FOUND", "Chat session not found.")
        return True

    # ---- Prompts & Progressive Skills ----

    async def list_prompts(self, *, owner_user_id: str) -> list[ChatPromptRecord]:
        return await self._repo.list_prompts(owner_user_id=owner_user_id)

    async def create_prompt(
        self,
        *,
        owner_user_id: str,
        label: str,
        content: str,
        is_default: bool = False,
    ) -> ChatPromptRecord:
        clean_label = label.strip()
        clean_content = content.strip()
        if not clean_label or len(clean_label) > 120:
            raise AppError("VALIDATION_INVALID_ARGUMENT", "Prompt label must be 1-120 chars.")
        if not clean_content or len(clean_content) > 12_000:
            raise AppError("VALIDATION_INVALID_ARGUMENT", "Prompt content must be 1-12000 chars.")
        return await self._repo.create_prompt(
            prompt_id=f"prm_{uuid4().hex}",
            owner_user_id=owner_user_id,
            label=clean_label,
            content=clean_content,
            is_default=is_default,
            now=self._clock(),
        )

    async def update_prompt(
        self,
        *,
        owner_user_id: str,
        prompt_id: str,
        label: str,
        content: str,
        is_default: bool = False,
    ) -> ChatPromptRecord:
        clean_label = label.strip()
        clean_content = content.strip()
        if not clean_label or len(clean_label) > 120:
            raise AppError("VALIDATION_INVALID_ARGUMENT", "Prompt label must be 1-120 chars.")
        if not clean_content or len(clean_content) > 12_000:
            raise AppError("VALIDATION_INVALID_ARGUMENT", "Prompt content must be 1-12000 chars.")
        updated = await self._repo.update_prompt(
            owner_user_id=owner_user_id,
            prompt_id=prompt_id,
            label=clean_label,
            content=clean_content,
            is_default=is_default,
            now=self._clock(),
        )
        if updated is None:
            raise AppError("RESOURCE_NOT_FOUND", "System prompt not found.")
        return updated

    async def delete_prompt(self, *, owner_user_id: str, prompt_id: str) -> bool:
        deleted = await self._repo.delete_prompt(
            owner_user_id=owner_user_id,
            prompt_id=prompt_id,
        )
        if not deleted:
            raise AppError("RESOURCE_NOT_FOUND", "System prompt not found.")
        return True

    async def list_skills(self, *, owner_user_id: str) -> list[ChatSkillRecord]:
        return await self._repo.list_skills(owner_user_id=owner_user_id)

    async def upload_skill(
        self,
        *,
        owner_user_id: str,
        filename: str | None,
        raw_bytes: bytes,
    ) -> ChatSkillRecord:
        validated = validate_skill_upload(
            filename,
            raw_bytes,
            max_bytes=self._settings.max_skill_bytes,
        )
        return await self._repo.create_skill(
            skill_id=f"skl_{uuid4().hex}",
            owner_user_id=owner_user_id,
            name=validated.name,
            filename=validated.filename,
            description=validated.description,
            content=validated.content,
            size_bytes=validated.size_bytes,
            now=self._clock(),
        )

    async def delete_skill(self, *, owner_user_id: str, skill_id: str) -> bool:
        deleted = await self._repo.delete_skill(owner_user_id=owner_user_id, skill_id=skill_id)
        if not deleted:
            raise AppError("RESOURCE_NOT_FOUND", "Skill not found.")
        return True

    async def list_tool_audits(
        self,
        *,
        owner_user_id: str,
        session_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[ToolCallAuditRecord], int]:
        return await self._repo.list_tool_audits(
            owner_user_id=owner_user_id,
            session_id=session_id,
            limit=limit,
            offset=offset,
        )

    # ---- Sliding-Window Compaction ----

    async def compact_session(
        self,
        *,
        owner_user_id: str,
        session_id: str,
    ) -> CompactionResult:
        session = await self._require_session(owner_user_id=owner_user_id, session_id=session_id)
        uncompacted_records = await self._repo.list_messages(
            owner_user_id=owner_user_id,
            session_id=session_id,
            after_sequence=session.summarized_until_seq,
            limit=500,
        )
        uncompacted = [
            CompactableMessage(
                sequence=m.sequence,
                role=m.role,
                content=m.content,
                token_estimate=m.token_estimate,
            )
            for m in uncompacted_records
        ]
        to_compact, new_until_seq = select_messages_for_compaction(
            uncompacted,
            sliding_window_messages=self._settings.sliding_window_messages,
        )
        if not to_compact:
            memory = build_memory_state(
                mode=session.memory_mode,
                context_window_tokens=session.context_window_tokens,
                estimated_tokens=session.estimated_context_tokens,
                summary_text=session.summary_text,
                summarized_until_seq=session.summarized_until_seq,
                uncompacted_messages=uncompacted,
                sliding_window_messages=self._settings.sliding_window_messages,
            )
            return CompactionResult(
                session=session,
                compacted_message_count=0,
                used_fallback=False,
                memory=memory,
            )

        used_fallback = False
        new_summary = ""
        compacted_count = len(to_compact)
        if self._model.is_configured:
            prompt, bounded_seq, bounded_count = build_compaction_prompt_with_boundary(
                existing_summary=session.summary_text,
                messages_to_compact=to_compact,
            )
            try:
                new_summary = await self._model.complete_text(
                    messages=[
                        {"role": "system", "content": "你是严谨的对话记忆压缩助手。"},
                        {"role": "user", "content": prompt},
                    ],
                    use_fast_model=True,
                )
                if new_summary.strip() and bounded_seq > 0:
                    # Only advance cursor to the last message actually included before truncation.
                    new_until_seq = bounded_seq
                    compacted_count = bounded_count
            except LlmChatError:
                new_summary = ""

        if not new_summary.strip():
            used_fallback = True
            new_summary, fb_seq, fb_count = fallback_extractive_summary_with_boundary(
                existing_summary=session.summary_text,
                messages_to_compact=to_compact,
            )
            if fb_seq > 0:
                new_until_seq = fb_seq
                compacted_count = fb_count

        remaining = [m for m in uncompacted if m.sequence > new_until_seq]
        domain = self._domains.get(session.domain_id)
        system_prompt = build_system_prompt(domain=domain, memory_summary=new_summary)
        recalculated = estimate_context_tokens(system_prompt=system_prompt, messages=remaining)

        updated = await self._repo.update_session(
            owner_user_id=owner_user_id,
            session_id=session_id,
            summary_text=new_summary,
            summarized_until_seq=new_until_seq,
            estimated_context_tokens=recalculated,
            now=self._clock(),
        )
        assert updated is not None
        memory = build_memory_state(
            mode=updated.memory_mode,
            context_window_tokens=updated.context_window_tokens,
            estimated_tokens=updated.estimated_context_tokens,
            summary_text=updated.summary_text,
            summarized_until_seq=updated.summarized_until_seq,
            uncompacted_messages=remaining,
            sliding_window_messages=self._settings.sliding_window_messages,
        )
        return CompactionResult(
            session=updated,
            compacted_message_count=compacted_count,
            used_fallback=used_fallback,
            memory=memory,
        )

    # ---- Chunk-Wise Streaming Agent Turn ----

    async def stream_turn(
        self,
        *,
        owner_user_id: str,
        session_id: str,
        content: str,
        is_disconnected: DisconnectCheck | None = None,
    ) -> AsyncIterator[ChatStreamEvent]:
        clean_input = content.strip()
        if not clean_input or len(clean_input) > 32_000:
            raise AppError(
                "VALIDATION_INVALID_ARGUMENT",
                "Message content must be between 1 and 32000 characters.",
            )

        session = await self._require_session(owner_user_id=owner_user_id, session_id=session_id)
        user_tokens = estimate_tokens(clean_input)
        user_msg = await self._repo.append_message(
            owner_user_id=owner_user_id,
            session_id=session.id,
            role="user",
            content=clean_input,
            token_estimate=user_tokens,
            now=self._clock(),
        )

        # Auto-title untitled session on first user message.
        if session.title == DEFAULT_SESSION_TITLE and user_msg.sequence == 1:
            auto_title = " ".join(clean_input.split())[:60]
            refreshed = await self._repo.update_session(
                owner_user_id=owner_user_id,
                session_id=session.id,
                title=auto_title,
                now=self._clock(),
            )
            if refreshed is not None:
                session = refreshed

        domain = self._domains.get(session.domain_id)
        user_prompt_text: str | None = None
        if session.system_prompt_id is not None:
            prompt_rec = await self._repo.get_prompt(
                owner_user_id=owner_user_id,
                prompt_id=session.system_prompt_id,
            )
            if prompt_rec is not None:
                user_prompt_text = prompt_rec.content

        # Single bulk query for selected skills (no N+1).
        selected_skills = await self._repo.get_skills_by_ids(
            owner_user_id=owner_user_id,
            skill_ids=session.skill_ids,
        )
        skill_metas = [
            ProgressiveSkillMeta(
                id=sk.id,
                name=sk.name,
                description=sk.description,
                content=sk.content,
            )
            for sk in selected_skills
        ]
        skills_by_name = {sk.name: sk for sk in skill_metas}

        # Single cached, fault-tolerant discovery of user's enabled MCP tools.
        mcp_discovery = await self._mcp_service.discover_enabled_tools(
            owner_user_id=owner_user_id,
            reserved_names=BUILTIN_TOOL_NAMES,
        )
        for warning in mcp_discovery.warnings:
            yield ChatStreamEvent("chat.warning", {"message": warning})
        mcp_tools_by_name: dict[str, ResolvedMcpTool] = {
            item.exposed_name: item for item in mcp_discovery.tools
        }

        tool_specs = _build_tool_specs(has_skills=bool(skill_metas), mcp_tools=mcp_discovery.tools)
        tool_schema_dicts = [spec.to_openai_dict() for spec in tool_specs]

        # Check auto-compaction before assembling final LLM context (fetch newest window!).
        uncompacted_records = await self._repo.list_recent_messages(
            owner_user_id=owner_user_id,
            session_id=session.id,
            after_sequence=session.summarized_until_seq,
            limit=500,
        )
        uncompacted = [
            CompactableMessage(
                sequence=m.sequence,
                role=m.role,
                content=m.content,
                token_estimate=m.token_estimate,
            )
            for m in uncompacted_records
        ]
        system_prompt = build_system_prompt(
            domain=domain,
            user_prompt=user_prompt_text,
            skills=skill_metas,
            memory_summary=session.summary_text,
        )
        estimated_now = estimate_context_tokens(
            system_prompt=system_prompt,
            messages=uncompacted,
            tool_schemas=tool_schema_dicts,
        )
        if should_auto_compact(
            mode=session.memory_mode,
            uncompacted_messages=uncompacted,
            estimated_tokens=estimated_now,
            context_window_tokens=session.context_window_tokens,
            settings=self._settings,
        ):
            compacted = await self.compact_session(
                owner_user_id=owner_user_id,
                session_id=session.id,
            )
            session = compacted.session
            uncompacted_records = await self._repo.list_recent_messages(
                owner_user_id=owner_user_id,
                session_id=session.id,
                after_sequence=session.summarized_until_seq,
                limit=500,
            )
            uncompacted = [
                CompactableMessage(
                    sequence=m.sequence,
                    role=m.role,
                    content=m.content,
                    token_estimate=m.token_estimate,
                )
                for m in uncompacted_records
            ]
            system_prompt = build_system_prompt(
                domain=domain,
                user_prompt=user_prompt_text,
                skills=skill_metas,
                memory_summary=session.summary_text,
            )

        llm_messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        for rec in uncompacted_records:
            if rec.role in {"user", "assistant"}:
                llm_messages.append({"role": rec.role, "content": rec.content})

        accumulated_content: list[str] = []
        accumulated_reasoning: list[str] = []
        recorded_tool_calls: list[dict[str, Any]] = []
        recorded_citations: list[dict[str, Any]] = []
        loaded_skill_texts: list[str] = []
        active_audit_id: str | None = None
        active_audit_started: float = 0.0
        provider_total_tokens: int | None = None
        assistant_persisted = False
        stream_started_at = monotonic()
        stream_deadline = stream_started_at + self._settings.stream_timeout_seconds

        try:
            for _round in range(self._settings.max_tool_rounds):
                if is_disconnected is not None and await is_disconnected():
                    raise asyncio.CancelledError("Client disconnected.")
                if monotonic() > stream_deadline:
                    raise LlmChatError("Chat stream exceeded wall-clock timeout.")

                round_content: list[str] = []
                round_tool_calls: list[LlmToolCall] = []

                stream_iter = self._model.stream_chat(
                    messages=llm_messages,
                    tools=tool_specs,
                    use_fast_model=False,
                ).__aiter__()
                while True:
                    remaining_stream = stream_deadline - monotonic()
                    if remaining_stream <= 0:
                        raise LlmChatError("Chat stream exceeded wall-clock timeout.")
                    try:
                        chunk = await asyncio.wait_for(
                            stream_iter.__anext__(),
                            timeout=remaining_stream,
                        )
                    except StopAsyncIteration:
                        break
                    except asyncio.TimeoutError as exc:
                        raise LlmChatError("Chat stream exceeded wall-clock timeout.") from exc
                    if is_disconnected is not None and await is_disconnected():
                        raise asyncio.CancelledError("Client disconnected.")
                    if monotonic() > stream_deadline:
                        raise LlmChatError("Chat stream exceeded wall-clock timeout.")
                    if chunk.reasoning_delta:
                        accumulated_reasoning.append(chunk.reasoning_delta)
                        yield ChatStreamEvent(
                            "reasoning.delta",
                            {"delta": chunk.reasoning_delta},
                        )
                    if chunk.content_delta:
                        round_content.append(chunk.content_delta)
                        accumulated_content.append(chunk.content_delta)
                        yield ChatStreamEvent(
                            "content.delta",
                            {"delta": chunk.content_delta},
                        )
                    if chunk.tool_calls:
                        round_tool_calls.extend(chunk.tool_calls)
                    if chunk.usage_total_tokens is not None:
                        provider_total_tokens = chunk.usage_total_tokens

                if not round_tool_calls:
                    break

                # Record assistant tool-call message for the next model round.
                llm_messages.append(
                    {
                        "role": "assistant",
                        "content": "".join(round_content),
                        "tool_calls": [
                            {
                                "id": tc.id,
                                "type": "function",
                                "function": {
                                    "name": tc.name,
                                    "arguments": json.dumps(tc.arguments, ensure_ascii=False),
                                },
                            }
                            for tc in round_tool_calls
                        ],
                    }
                )

                if monotonic() >= stream_deadline:
                    raise LlmChatError("Chat stream exceeded wall-clock timeout.")

                for tc in round_tool_calls[:8]:
                    if is_disconnected is not None and await is_disconnected():
                        raise asyncio.CancelledError("Client disconnected.")
                    remaining_budget = stream_deadline - monotonic()
                    if remaining_budget <= 0:
                        raise LlmChatError("Chat stream exceeded wall-clock timeout.")

                    server_name = (
                        mcp_tools_by_name[tc.name].server.name
                        if tc.name in mcp_tools_by_name
                        else "builtin"
                    )
                    redacted_args = json.dumps(
                        redact_value(tc.arguments),
                        ensure_ascii=False,
                    )[:1500]
                    audit_id = f"aud_{uuid4().hex}"
                    active_audit_id = audit_id
                    active_audit_started = monotonic()
                    await self._repo.start_tool_audit(
                        audit_id=audit_id,
                        owner_user_id=owner_user_id,
                        session_id=session.id,
                        job_id=None,
                        tool_name=tc.name,
                        server_name=server_name,
                        arguments_summary=redacted_args,
                        now=self._clock(),
                    )
                    yield ChatStreamEvent(
                        "tool.call",
                        {
                            "callId": tc.id,
                            "auditId": audit_id,
                            "toolName": tc.name,
                            "serverName": server_name,
                            "status": "started",
                        },
                    )

                    remaining_exec = stream_deadline - monotonic()
                    if remaining_exec <= 0:
                        latency_ms = int((monotonic() - active_audit_started) * 1000)
                        timeout_msg = "Chat stream exceeded wall-clock timeout."
                        await self._repo.finish_tool_audit(
                            audit_id=audit_id,
                            status="error",
                            result_summary=None,
                            error_summary=timeout_msg,
                            latency_ms=latency_ms,
                            now=self._clock(),
                        )
                        active_audit_id = None
                        raise LlmChatError(timeout_msg)

                    try:
                        tool_output, summary, new_citations = await asyncio.wait_for(
                            self._execute_tool(
                                owner_user_id=owner_user_id,
                                tool_call=tc,
                                skills_by_name=skills_by_name,
                                loaded_skill_texts=loaded_skill_texts,
                                mcp_tools_by_name=mcp_tools_by_name,
                            ),
                            timeout=remaining_exec,
                        )
                        latency_ms = int((monotonic() - active_audit_started) * 1000)
                        await self._repo.finish_tool_audit(
                            audit_id=audit_id,
                            status="succeeded",
                            result_summary=redact_text(summary)[:1500],
                            error_summary=None,
                            latency_ms=latency_ms,
                            now=self._clock(),
                        )
                        active_audit_id = None

                        for cit in new_citations:
                            recorded_citations.append(cit)
                            yield ChatStreamEvent("reference.source", {"reference": cit})

                        tc_summary = {
                            "callId": tc.id,
                            "auditId": audit_id,
                            "toolName": tc.name,
                            "serverName": server_name,
                            "status": "succeeded",
                            "resultSummary": redact_text(summary)[:500],
                            "latencyMs": latency_ms,
                        }
                        recorded_tool_calls.append(tc_summary)
                        yield ChatStreamEvent("tool.call", tc_summary)
                        llm_messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "name": tc.name,
                                "content": tool_output,
                            }
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        latency_ms = int((monotonic() - active_audit_started) * 1000)
                        err_summary = redact_text(str(exc))[:400]
                        await self._repo.finish_tool_audit(
                            audit_id=audit_id,
                            status="error",
                            result_summary=None,
                            error_summary=err_summary,
                            latency_ms=latency_ms,
                            now=self._clock(),
                        )
                        active_audit_id = None
                        tc_err = {
                            "callId": tc.id,
                            "auditId": audit_id,
                            "toolName": tc.name,
                            "serverName": server_name,
                            "status": "error",
                            "error": err_summary,
                            "latencyMs": latency_ms,
                        }
                        recorded_tool_calls.append(tc_err)
                        yield ChatStreamEvent("tool.call", tc_err)
                        llm_messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "name": tc.name,
                                "content": f"Tool execution error: {err_summary}",
                            }
                        )
            else:
                yield ChatStreamEvent(
                    "chat.warning",
                    {"message": f"Reached max tool rounds ({self._settings.max_tool_rounds})."},
                )

            final_text = "".join(accumulated_content).strip()
            final_reasoning = "".join(accumulated_reasoning).strip() or None
            assistant_tokens = estimate_tokens(final_text)
            assistant_msg = await self._repo.append_message(
                owner_user_id=owner_user_id,
                session_id=session.id,
                role="assistant",
                content=final_text,
                reasoning=final_reasoning,
                tool_calls=recorded_tool_calls,
                citations=recorded_citations,
                token_estimate=assistant_tokens,
                now=self._clock(),
            )
            assistant_persisted = True

            all_uncompacted = [
                *uncompacted,
                CompactableMessage(
                    sequence=assistant_msg.sequence,
                    role="assistant",
                    content=assistant_msg.content,
                    token_estimate=assistant_tokens,
                ),
            ]
            computed_tokens = provider_total_tokens or estimate_context_tokens(
                system_prompt=system_prompt,
                messages=all_uncompacted,
                tool_schemas=tool_schema_dicts,
                loaded_skill_texts=loaded_skill_texts,
            )
            updated_session = await self._repo.update_session(
                owner_user_id=owner_user_id,
                session_id=session.id,
                estimated_context_tokens=computed_tokens,
                now=self._clock(),
            )
            eff_session = updated_session or session
            memory_state = build_memory_state(
                mode=eff_session.memory_mode,
                context_window_tokens=eff_session.context_window_tokens,
                estimated_tokens=eff_session.estimated_context_tokens,
                summary_text=eff_session.summary_text,
                summarized_until_seq=eff_session.summarized_until_seq,
                uncompacted_messages=all_uncompacted,
                sliding_window_messages=self._settings.sliding_window_messages,
            )
            yield ChatStreamEvent(
                "chat.complete",
                {
                    "sessionId": eff_session.id,
                    "title": eff_session.title,
                    "userMessageId": user_msg.id,
                    "assistantMessageId": assistant_msg.id,
                    "memory": _memory_payload(memory_state),
                },
            )
        except asyncio.CancelledError:
            if active_audit_id is not None:
                latency_ms = int((monotonic() - active_audit_started) * 1000)
                with suppress(Exception):
                    await self._repo.finish_tool_audit(
                        audit_id=active_audit_id,
                        status="cancelled",
                        result_summary=None,
                        error_summary="Cancelled due to client disconnect.",
                        latency_ms=latency_ms,
                        now=self._clock(),
                    )
            partial = "".join(accumulated_content).strip()
            if partial and not assistant_persisted:
                with suppress(Exception):
                    await self._repo.append_message(
                        owner_user_id=owner_user_id,
                        session_id=session.id,
                        role="assistant",
                        content=partial,
                        reasoning="".join(accumulated_reasoning).strip() or None,
                        tool_calls=recorded_tool_calls,
                        citations=recorded_citations,
                        token_estimate=estimate_tokens(partial),
                        now=self._clock(),
                    )
            raise
        except LlmChatError as exc:
            yield ChatStreamEvent(
                "chat.error",
                {"code": "SYSTEM_UNAVAILABLE", "message": redact_text(str(exc))},
            )

    async def _execute_tool(
        self,
        *,
        owner_user_id: str,
        tool_call: LlmToolCall,
        skills_by_name: Mapping[str, ProgressiveSkillMeta],
        loaded_skill_texts: list[str],
        mcp_tools_by_name: Mapping[str, ResolvedMcpTool],
    ) -> tuple[str, str, list[dict[str, Any]]]:
        name = tool_call.name
        args = tool_call.arguments

        if name == "get_current_time":
            iso_now = self._clock().isoformat()
            return json.dumps({"utc": iso_now}), f"UTC {iso_now}", []

        if name == "load_skill":
            skill_name = str(args.get("name", "")).strip()
            skill = skills_by_name.get(skill_name)
            if skill is None:
                raise ValueError(f"Skill '{skill_name}' is not enabled for this session.")
            loaded_skill_texts.append(skill.content)
            return skill.content, f"Loaded skill '{skill.name}' ({len(skill.content)} chars).", []

        if name == "knowledge_retrieval":
            query = str(args.get("query", "")).strip()
            if not query:
                raise ValueError("knowledge_retrieval requires a non-empty 'query'.")
            top_k_raw = args.get("topK")
            top_k = (
                int(top_k_raw)
                if isinstance(top_k_raw, int) and not isinstance(top_k_raw, bool)
                else None
            )
            kb_ids = _optional_str_list(args.get("knowledgeBaseIds"))
            doc_ids = _optional_str_list(args.get("documentIds"))
            ktypes = _optional_str_list(args.get("knowledgeTypes"))
            result = await self._retrieval.search(
                owner_user_id=owner_user_id,
                query=query,
                knowledge_base_ids=kb_ids,
                document_ids=doc_ids,
                knowledge_types=ktypes,
                top_k=top_k,
                mode="hybrid",
                use_rerank=True,
            )
            if not result.hits:
                empty_payload: dict[str, Any] = {
                    "hits": [],
                    "message": "No matching knowledge found.",
                }
                return (
                    json.dumps(empty_payload, ensure_ascii=False),
                    "0 hits",
                    [],
                )
            citations = [
                {
                    "citationId": f"cit_{hit.chunk_id}",
                    "chunkId": hit.chunk_id,
                    "documentId": hit.document_id,
                    "knowledgeBaseId": hit.knowledge_base_id,
                    "filename": hit.filename,
                    "knowledgeType": hit.knowledge_type,
                    "headingPath": hit.heading_path,
                    "pageNumber": hit.page_number,
                    "excerpt": hit.excerpt,
                    "score": hit.score,
                    "vectorRank": hit.vector_rank,
                    "vectorScore": hit.vector_score,
                    "lexicalRank": hit.lexical_rank,
                    "lexicalScore": hit.lexical_score,
                    "rrfScore": hit.rrf_score,
                    "rerankRank": hit.rerank_rank,
                    "rerankScore": hit.rerank_score,
                }
                for hit in result.hits
            ]
            payload = {
                "hits": [
                    {
                        "filename": hit.filename,
                        "headingPath": hit.heading_path,
                        "pageNumber": hit.page_number,
                        "content": hit.content,
                        "score": hit.score,
                    }
                    for hit in result.hits
                ],
                "degraded": result.degraded,
            }
            return (
                json.dumps(payload, ensure_ascii=False),
                f"{len(result.hits)} hits (degraded={result.degraded})",
                citations,
            )

        mcp_tool = mcp_tools_by_name.get(name)
        if mcp_tool is not None:
            output = await self._mcp_client.call_tool(mcp_tool, args)
            return output, output[:300], []

        raise ValueError(f"Unknown tool '{name}'.")

    async def _require_session(
        self,
        *,
        owner_user_id: str,
        session_id: str,
    ) -> ChatSessionRecord:
        session = await self._repo.get_session(
            owner_user_id=owner_user_id,
            session_id=session_id,
        )
        if session is None:
            raise AppError("RESOURCE_NOT_FOUND", "Chat session not found.")
        return session


def _build_tool_specs(
    *,
    has_skills: bool,
    mcp_tools: Sequence[ResolvedMcpTool],
) -> list[LlmToolSpec]:
    specs: list[LlmToolSpec] = [
        LlmToolSpec(
            name="knowledge_retrieval",
            description="检索当前用户知识库中的文档片段与可溯源引用，仅在需要事实依据时调用。",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "检索关键词或问题"},
                    "topK": {"type": "integer", "minimum": 1, "maximum": 30},
                    "knowledgeBaseIds": {"type": "array", "items": {"type": "string"}},
                    "documentIds": {"type": "array", "items": {"type": "string"}},
                    "knowledgeTypes": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["query"],
            },
        ),
        LlmToolSpec(
            name="get_current_time",
            description="获取当前 UTC 时间（ISO-8601 格式）。",
            parameters={"type": "object", "properties": {}},
        ),
    ]
    if has_skills:
        specs.append(
            LlmToolSpec(
                name="load_skill",
                description="按名称加载本会话已启用技能的完整 Markdown 指令正文。",
                parameters={
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "技能的 kebab-case 名称"}
                    },
                    "required": ["name"],
                },
            )
        )
    for mcp_tool in mcp_tools:
        specs.append(
            LlmToolSpec(
                name=mcp_tool.exposed_name,
                description=mcp_tool.description or f"MCP tool from {mcp_tool.server.name}",
                parameters=dict(mcp_tool.input_schema),
            )
        )
    return specs


def _validate_memory_mode(raw: str) -> MemoryMode:
    cleaned = raw.strip()
    if cleaned not in SUPPORTED_MEMORY_MODES:
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            "memoryMode must be 'auto_70', 'every_30_turns', or 'manual'.",
        )
    return cleaned  # type: ignore[return-value]


def _optional_str_list(value: Any) -> list[str] | None:
    if not isinstance(value, list):
        return None
    raw_items = cast(list[Any], value)
    items = [str(item).strip() for item in raw_items if isinstance(item, str) and item.strip()]
    return items or None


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
