"""Owner-scoped Chat sessions, messages, prompts, skills, and tool audit repository."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol, cast
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from workbench.chat.memory import MemoryMode
from workbench.errors import AppError
from workbench.storage.models import (
    ChatMessageModel,
    ChatPromptModel,
    ChatSessionModel,
    ChatSkillModel,
    ToolCallAuditModel,
    ensure_utc,
    optional_utc,
)


@dataclass(frozen=True, slots=True)
class ChatSessionRecord:
    id: str
    owner_user_id: str
    title: str
    domain_id: str
    memory_mode: MemoryMode
    summary_text: str
    summarized_until_seq: int
    context_window_tokens: int
    estimated_context_tokens: int
    system_prompt_id: str | None
    skill_ids: tuple[str, ...]
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class ChatMessageRecord:
    id: str
    session_id: str
    owner_user_id: str
    sequence: int
    role: str
    content: str
    reasoning: str | None
    tool_calls: list[dict[str, Any]]
    citations: list[dict[str, Any]]
    token_estimate: int
    created_at: datetime


@dataclass(frozen=True, slots=True)
class ChatPromptRecord:
    id: str
    owner_user_id: str
    label: str
    content: str
    is_default: bool
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class ChatSkillRecord:
    id: str
    owner_user_id: str
    name: str
    filename: str
    description: str
    content: str
    size_bytes: int
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class ToolCallAuditRecord:
    id: str
    owner_user_id: str
    session_id: str | None
    job_id: str | None
    tool_name: str
    server_name: str | None
    arguments_summary: str
    result_summary: str | None
    status: str
    error_summary: str | None
    latency_ms: int | None
    created_at: datetime
    finished_at: datetime | None


class ChatRepository(Protocol):
    async def create_session(
        self,
        *,
        session_id: str,
        owner_user_id: str,
        title: str,
        domain_id: str,
        memory_mode: MemoryMode,
        context_window_tokens: int,
        system_prompt_id: str | None,
        skill_ids: Sequence[str],
        now: datetime,
    ) -> ChatSessionRecord: ...

    async def list_sessions(
        self,
        *,
        owner_user_id: str,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[ChatSessionRecord], int]: ...

    async def get_session(
        self,
        *,
        owner_user_id: str,
        session_id: str,
    ) -> ChatSessionRecord | None: ...

    async def update_session(
        self,
        *,
        owner_user_id: str,
        session_id: str,
        title: str | None = None,
        memory_mode: MemoryMode | None = None,
        system_prompt_id: str | None = None,
        clear_system_prompt: bool = False,
        skill_ids: Sequence[str] | None = None,
        summary_text: str | None = None,
        summarized_until_seq: int | None = None,
        estimated_context_tokens: int | None = None,
        now: datetime,
    ) -> ChatSessionRecord | None: ...

    async def clear_session_messages(
        self,
        *,
        owner_user_id: str,
        session_id: str,
        now: datetime,
    ) -> ChatSessionRecord | None: ...

    async def delete_session(self, *, owner_user_id: str, session_id: str) -> bool: ...

    async def append_message(
        self,
        *,
        owner_user_id: str,
        session_id: str,
        role: str,
        content: str,
        reasoning: str | None = None,
        tool_calls: Sequence[Mapping[str, Any]] = (),
        citations: Sequence[Mapping[str, Any]] = (),
        token_estimate: int = 0,
        now: datetime,
    ) -> ChatMessageRecord: ...

    async def list_messages(
        self,
        *,
        owner_user_id: str,
        session_id: str,
        after_sequence: int = 0,
        limit: int = 200,
    ) -> list[ChatMessageRecord]: ...

    async def list_recent_messages(
        self,
        *,
        owner_user_id: str,
        session_id: str,
        after_sequence: int = 0,
        limit: int = 500,
    ) -> list[ChatMessageRecord]: ...

    async def list_prompts(self, *, owner_user_id: str) -> list[ChatPromptRecord]: ...

    async def get_prompt(
        self,
        *,
        owner_user_id: str,
        prompt_id: str,
    ) -> ChatPromptRecord | None: ...

    async def create_prompt(
        self,
        *,
        prompt_id: str,
        owner_user_id: str,
        label: str,
        content: str,
        is_default: bool,
        now: datetime,
    ) -> ChatPromptRecord: ...

    async def update_prompt(
        self,
        *,
        owner_user_id: str,
        prompt_id: str,
        label: str,
        content: str,
        is_default: bool,
        now: datetime,
    ) -> ChatPromptRecord | None: ...

    async def delete_prompt(self, *, owner_user_id: str, prompt_id: str) -> bool: ...

    async def list_skills(self, *, owner_user_id: str) -> list[ChatSkillRecord]: ...

    async def get_skills_by_ids(
        self,
        *,
        owner_user_id: str,
        skill_ids: Sequence[str],
    ) -> list[ChatSkillRecord]: ...

    async def create_skill(
        self,
        *,
        skill_id: str,
        owner_user_id: str,
        name: str,
        filename: str,
        description: str,
        content: str,
        size_bytes: int,
        now: datetime,
    ) -> ChatSkillRecord: ...

    async def delete_skill(self, *, owner_user_id: str, skill_id: str) -> bool: ...

    async def start_tool_audit(
        self,
        *,
        audit_id: str,
        owner_user_id: str,
        session_id: str | None,
        job_id: str | None,
        tool_name: str,
        server_name: str | None,
        arguments_summary: str,
        now: datetime,
    ) -> ToolCallAuditRecord: ...

    async def finish_tool_audit(
        self,
        *,
        audit_id: str,
        status: str,
        result_summary: str | None,
        error_summary: str | None,
        latency_ms: int,
        now: datetime,
    ) -> ToolCallAuditRecord | None: ...

    async def list_tool_audits(
        self,
        *,
        owner_user_id: str,
        session_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[ToolCallAuditRecord], int]: ...


class SqlAlchemyChatRepository:
    """Owner-scoped SQLAlchemy repository for chat, prompts, skills, and tool audits."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def create_session(
        self,
        *,
        session_id: str,
        owner_user_id: str,
        title: str,
        domain_id: str,
        memory_mode: MemoryMode,
        context_window_tokens: int,
        system_prompt_id: str | None,
        skill_ids: Sequence[str],
        now: datetime,
    ) -> ChatSessionRecord:
        model = ChatSessionModel(
            id=session_id,
            owner_user_id=owner_user_id,
            title=title,
            domain_id=domain_id,
            memory_mode=memory_mode,
            summary_text="",
            summarized_until_seq=0,
            context_window_tokens=context_window_tokens,
            estimated_context_tokens=0,
            system_prompt_id=system_prompt_id,
            skill_ids_json=list(dict.fromkeys(skill_ids)),
            created_at=now,
            updated_at=now,
        )
        async with self._session_factory() as session:
            session.add(model)
            await session.commit()
        return _to_session(model)

    async def list_sessions(
        self,
        *,
        owner_user_id: str,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[ChatSessionRecord], int]:
        async with self._session_factory() as session:
            total_stmt = (
                sa.select(sa.func.count())
                .select_from(ChatSessionModel)
                .where(ChatSessionModel.owner_user_id == owner_user_id)
            )
            total = int((await session.execute(total_stmt)).scalar_one())
            stmt = (
                sa.select(ChatSessionModel)
                .where(ChatSessionModel.owner_user_id == owner_user_id)
                .order_by(ChatSessionModel.updated_at.desc())
                .limit(limit)
                .offset(offset)
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [_to_session(item) for item in rows], total

    async def get_session(
        self,
        *,
        owner_user_id: str,
        session_id: str,
    ) -> ChatSessionRecord | None:
        stmt = sa.select(ChatSessionModel).where(
            ChatSessionModel.id == session_id,
            ChatSessionModel.owner_user_id == owner_user_id,
        )
        async with self._session_factory() as session:
            row = (await session.execute(stmt)).scalar_one_or_none()
            return _to_session(row) if row is not None else None

    async def update_session(
        self,
        *,
        owner_user_id: str,
        session_id: str,
        title: str | None = None,
        memory_mode: MemoryMode | None = None,
        system_prompt_id: str | None = None,
        clear_system_prompt: bool = False,
        skill_ids: Sequence[str] | None = None,
        summary_text: str | None = None,
        summarized_until_seq: int | None = None,
        estimated_context_tokens: int | None = None,
        now: datetime,
    ) -> ChatSessionRecord | None:
        async with self._session_factory() as session:
            stmt = sa.select(ChatSessionModel).where(
                ChatSessionModel.id == session_id,
                ChatSessionModel.owner_user_id == owner_user_id,
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                return None
            if title is not None:
                row.title = title
            if memory_mode is not None:
                row.memory_mode = memory_mode
            if clear_system_prompt:
                row.system_prompt_id = None
            elif system_prompt_id is not None:
                row.system_prompt_id = system_prompt_id
            if skill_ids is not None:
                row.skill_ids_json = list(dict.fromkeys(skill_ids))
            if summary_text is not None:
                row.summary_text = summary_text
            if summarized_until_seq is not None:
                row.summarized_until_seq = summarized_until_seq
            if estimated_context_tokens is not None:
                row.estimated_context_tokens = estimated_context_tokens
            row.updated_at = now
            await session.commit()
            return _to_session(row)

    async def clear_session_messages(
        self,
        *,
        owner_user_id: str,
        session_id: str,
        now: datetime,
    ) -> ChatSessionRecord | None:
        async with self._session_factory() as session:
            stmt = sa.select(ChatSessionModel).where(
                ChatSessionModel.id == session_id,
                ChatSessionModel.owner_user_id == owner_user_id,
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                return None
            await session.execute(
                sa.delete(ChatMessageModel).where(
                    ChatMessageModel.session_id == session_id,
                    ChatMessageModel.owner_user_id == owner_user_id,
                )
            )
            row.summary_text = ""
            row.summarized_until_seq = 0
            row.estimated_context_tokens = 0
            row.updated_at = now
            await session.commit()
            return _to_session(row)

    async def delete_session(self, *, owner_user_id: str, session_id: str) -> bool:
        stmt = sa.delete(ChatSessionModel).where(
            ChatSessionModel.id == session_id,
            ChatSessionModel.owner_user_id == owner_user_id,
        )
        async with self._session_factory() as session:
            result = cast(CursorResult[Any], await session.execute(stmt))
            await session.commit()
            return int(result.rowcount or 0) > 0

    async def append_message(
        self,
        *,
        owner_user_id: str,
        session_id: str,
        role: str,
        content: str,
        reasoning: str | None = None,
        tool_calls: Sequence[Mapping[str, Any]] = (),
        citations: Sequence[Mapping[str, Any]] = (),
        token_estimate: int = 0,
        now: datetime,
    ) -> ChatMessageRecord:
        for _ in range(5):
            async with self._session_factory() as session:
                max_seq_stmt = sa.select(
                    sa.func.coalesce(sa.func.max(ChatMessageModel.sequence), 0)
                ).where(ChatMessageModel.session_id == session_id)
                next_seq = int((await session.execute(max_seq_stmt)).scalar_one()) + 1
                model = ChatMessageModel(
                    id=f"msg_{uuid4().hex}",
                    session_id=session_id,
                    owner_user_id=owner_user_id,
                    sequence=next_seq,
                    role=role,
                    content=content,
                    reasoning=reasoning,
                    tool_calls_json=[dict(tc) for tc in tool_calls],
                    citations_json=[dict(cit) for cit in citations],
                    token_estimate=token_estimate,
                    created_at=now,
                )
                session.add(model)
                await session.execute(
                    sa.update(ChatSessionModel)
                    .where(
                        ChatSessionModel.id == session_id,
                        ChatSessionModel.owner_user_id == owner_user_id,
                    )
                    .values(updated_at=now)
                )
                try:
                    await session.commit()
                    return _to_message(model)
                except IntegrityError:
                    await session.rollback()
        raise RuntimeError(f"Failed to append chat message to session {session_id}.")

    async def list_messages(
        self,
        *,
        owner_user_id: str,
        session_id: str,
        after_sequence: int = 0,
        limit: int = 200,
    ) -> list[ChatMessageRecord]:
        stmt = (
            sa.select(ChatMessageModel)
            .where(
                ChatMessageModel.session_id == session_id,
                ChatMessageModel.owner_user_id == owner_user_id,
                ChatMessageModel.sequence > after_sequence,
            )
            .order_by(ChatMessageModel.sequence.asc())
            .limit(limit)
        )
        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).scalars().all()
            return [_to_message(item) for item in rows]

    async def list_recent_messages(
        self,
        *,
        owner_user_id: str,
        session_id: str,
        after_sequence: int = 0,
        limit: int = 500,
    ) -> list[ChatMessageRecord]:
        stmt = (
            sa.select(ChatMessageModel)
            .where(
                ChatMessageModel.session_id == session_id,
                ChatMessageModel.owner_user_id == owner_user_id,
                ChatMessageModel.sequence > after_sequence,
            )
            .order_by(ChatMessageModel.sequence.desc())
            .limit(limit)
        )
        async with self._session_factory() as session:
            rows = list((await session.execute(stmt)).scalars().all())
            rows.reverse()
            return [_to_message(item) for item in rows]

    async def list_prompts(self, *, owner_user_id: str) -> list[ChatPromptRecord]:
        stmt = (
            sa.select(ChatPromptModel)
            .where(ChatPromptModel.owner_user_id == owner_user_id)
            .order_by(ChatPromptModel.is_default.desc(), ChatPromptModel.created_at.asc())
        )
        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).scalars().all()
            return [_to_prompt(item) for item in rows]

    async def get_prompt(
        self,
        *,
        owner_user_id: str,
        prompt_id: str,
    ) -> ChatPromptRecord | None:
        stmt = sa.select(ChatPromptModel).where(
            ChatPromptModel.id == prompt_id,
            ChatPromptModel.owner_user_id == owner_user_id,
        )
        async with self._session_factory() as session:
            row = (await session.execute(stmt)).scalar_one_or_none()
            return _to_prompt(row) if row is not None else None

    async def create_prompt(
        self,
        *,
        prompt_id: str,
        owner_user_id: str,
        label: str,
        content: str,
        is_default: bool,
        now: datetime,
    ) -> ChatPromptRecord:
        async with self._session_factory() as session:
            if is_default:
                await session.execute(
                    sa.update(ChatPromptModel)
                    .where(ChatPromptModel.owner_user_id == owner_user_id)
                    .values(is_default=False)
                )
            model = ChatPromptModel(
                id=prompt_id,
                owner_user_id=owner_user_id,
                label=label,
                content=content,
                is_default=is_default,
                created_at=now,
                updated_at=now,
            )
            session.add(model)
            await session.commit()
            return _to_prompt(model)

    async def update_prompt(
        self,
        *,
        owner_user_id: str,
        prompt_id: str,
        label: str,
        content: str,
        is_default: bool,
        now: datetime,
    ) -> ChatPromptRecord | None:
        async with self._session_factory() as session:
            stmt = sa.select(ChatPromptModel).where(
                ChatPromptModel.id == prompt_id,
                ChatPromptModel.owner_user_id == owner_user_id,
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                return None
            if is_default:
                await session.execute(
                    sa.update(ChatPromptModel)
                    .where(ChatPromptModel.owner_user_id == owner_user_id)
                    .values(is_default=False)
                )
            row.label = label
            row.content = content
            row.is_default = is_default
            row.updated_at = now
            await session.commit()
            return _to_prompt(row)

    async def delete_prompt(self, *, owner_user_id: str, prompt_id: str) -> bool:
        async with self._session_factory() as session:
            await session.execute(
                sa.update(ChatSessionModel)
                .where(
                    ChatSessionModel.owner_user_id == owner_user_id,
                    ChatSessionModel.system_prompt_id == prompt_id,
                )
                .values(system_prompt_id=None)
            )
            result = cast(
                CursorResult[Any],
                await session.execute(
                    sa.delete(ChatPromptModel).where(
                        ChatPromptModel.id == prompt_id,
                        ChatPromptModel.owner_user_id == owner_user_id,
                    )
                ),
            )
            await session.commit()
            return int(result.rowcount or 0) > 0

    async def list_skills(self, *, owner_user_id: str) -> list[ChatSkillRecord]:
        stmt = (
            sa.select(ChatSkillModel)
            .where(ChatSkillModel.owner_user_id == owner_user_id)
            .order_by(ChatSkillModel.created_at.asc())
        )
        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).scalars().all()
            return [_to_skill(item) for item in rows]

    async def get_skills_by_ids(
        self,
        *,
        owner_user_id: str,
        skill_ids: Sequence[str],
    ) -> list[ChatSkillRecord]:
        """Single bulk SELECT for selected skills (eliminates N+1 queries per turn)."""
        unique_ids = list(dict.fromkeys(skill_ids))
        if not unique_ids:
            return []
        stmt = sa.select(ChatSkillModel).where(
            ChatSkillModel.owner_user_id == owner_user_id,
            ChatSkillModel.id.in_(unique_ids),
        )
        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).scalars().all()
            by_id = {row.id: _to_skill(row) for row in rows}
            return [by_id[sid] for sid in unique_ids if sid in by_id]

    async def create_skill(
        self,
        *,
        skill_id: str,
        owner_user_id: str,
        name: str,
        filename: str,
        description: str,
        content: str,
        size_bytes: int,
        now: datetime,
    ) -> ChatSkillRecord:
        model = ChatSkillModel(
            id=skill_id,
            owner_user_id=owner_user_id,
            name=name,
            filename=filename,
            description=description,
            content=content,
            size_bytes=size_bytes,
            created_at=now,
            updated_at=now,
        )
        async with self._session_factory() as session:
            session.add(model)
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise AppError(
                    "BUSINESS_CONFLICT",
                    f"A skill named '{name}' already exists.",
                ) from exc
        return _to_skill(model)

    async def delete_skill(self, *, owner_user_id: str, skill_id: str) -> bool:
        async with self._session_factory() as session:
            # Remove deleted skill ID from user's sessions cleanly.
            sessions_stmt = sa.select(ChatSessionModel).where(
                ChatSessionModel.owner_user_id == owner_user_id
            )
            for chat_session in (await session.execute(sessions_stmt)).scalars().all():
                if skill_id in chat_session.skill_ids_json:
                    chat_session.skill_ids_json = [
                        item for item in chat_session.skill_ids_json if item != skill_id
                    ]
            result = cast(
                CursorResult[Any],
                await session.execute(
                    sa.delete(ChatSkillModel).where(
                        ChatSkillModel.id == skill_id,
                        ChatSkillModel.owner_user_id == owner_user_id,
                    )
                ),
            )
            await session.commit()
            return int(result.rowcount or 0) > 0

    async def start_tool_audit(
        self,
        *,
        audit_id: str,
        owner_user_id: str,
        session_id: str | None,
        job_id: str | None,
        tool_name: str,
        server_name: str | None,
        arguments_summary: str,
        now: datetime,
    ) -> ToolCallAuditRecord:
        model = ToolCallAuditModel(
            id=audit_id,
            owner_user_id=owner_user_id,
            session_id=session_id,
            job_id=job_id,
            tool_name=tool_name[:128],
            server_name=server_name[:120] if server_name is not None else None,
            arguments_summary=arguments_summary[:2000],
            result_summary=None,
            status="started",
            error_summary=None,
            latency_ms=None,
            created_at=now,
            finished_at=None,
        )
        async with self._session_factory() as session:
            session.add(model)
            await session.commit()
        return _to_audit(model)

    async def finish_tool_audit(
        self,
        *,
        audit_id: str,
        status: str,
        result_summary: str | None,
        error_summary: str | None,
        latency_ms: int,
        now: datetime,
    ) -> ToolCallAuditRecord | None:
        async with self._session_factory() as session:
            row = await session.get(ToolCallAuditModel, audit_id)
            if row is None:
                return None
            row.status = status
            row.result_summary = result_summary[:2000] if result_summary is not None else None
            row.error_summary = error_summary[:500] if error_summary is not None else None
            row.latency_ms = max(0, latency_ms)
            row.finished_at = now
            await session.commit()
            return _to_audit(row)

    async def list_tool_audits(
        self,
        *,
        owner_user_id: str,
        session_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[ToolCallAuditRecord], int]:
        filters = [ToolCallAuditModel.owner_user_id == owner_user_id]
        if session_id is not None:
            filters.append(ToolCallAuditModel.session_id == session_id)
        async with self._session_factory() as session:
            total_stmt = sa.select(sa.func.count()).select_from(ToolCallAuditModel).where(*filters)
            total = int((await session.execute(total_stmt)).scalar_one())
            stmt = (
                sa.select(ToolCallAuditModel)
                .where(*filters)
                .order_by(ToolCallAuditModel.created_at.desc())
                .limit(limit)
                .offset(offset)
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [_to_audit(item) for item in rows], total


def _to_session(model: ChatSessionModel) -> ChatSessionRecord:
    raw_mode = model.memory_mode
    mode: MemoryMode = (
        raw_mode if raw_mode in {"auto_70", "every_30_turns", "manual"} else "auto_70"
    )  # type: ignore[assignment]
    return ChatSessionRecord(
        id=model.id,
        owner_user_id=model.owner_user_id,
        title=model.title,
        domain_id=model.domain_id,
        memory_mode=mode,
        summary_text=model.summary_text,
        summarized_until_seq=int(model.summarized_until_seq),
        context_window_tokens=int(model.context_window_tokens),
        estimated_context_tokens=int(model.estimated_context_tokens),
        system_prompt_id=model.system_prompt_id,
        skill_ids=tuple(str(item) for item in model.skill_ids_json),
        created_at=ensure_utc(model.created_at),
        updated_at=ensure_utc(model.updated_at),
    )


def _to_message(model: ChatMessageModel) -> ChatMessageRecord:
    return ChatMessageRecord(
        id=model.id,
        session_id=model.session_id,
        owner_user_id=model.owner_user_id,
        sequence=int(model.sequence),
        role=model.role,
        content=model.content,
        reasoning=model.reasoning,
        tool_calls=[dict(item) for item in model.tool_calls_json],
        citations=[dict(item) for item in model.citations_json],
        token_estimate=int(model.token_estimate),
        created_at=ensure_utc(model.created_at),
    )


def _to_prompt(model: ChatPromptModel) -> ChatPromptRecord:
    return ChatPromptRecord(
        id=model.id,
        owner_user_id=model.owner_user_id,
        label=model.label,
        content=model.content,
        is_default=bool(model.is_default),
        created_at=ensure_utc(model.created_at),
        updated_at=ensure_utc(model.updated_at),
    )


def _to_skill(model: ChatSkillModel) -> ChatSkillRecord:
    return ChatSkillRecord(
        id=model.id,
        owner_user_id=model.owner_user_id,
        name=model.name,
        filename=model.filename,
        description=model.description,
        content=model.content,
        size_bytes=int(model.size_bytes),
        created_at=ensure_utc(model.created_at),
        updated_at=ensure_utc(model.updated_at),
    )


def _to_audit(model: ToolCallAuditModel) -> ToolCallAuditRecord:
    return ToolCallAuditRecord(
        id=model.id,
        owner_user_id=model.owner_user_id,
        session_id=model.session_id,
        job_id=model.job_id,
        tool_name=model.tool_name,
        server_name=model.server_name,
        arguments_summary=model.arguments_summary,
        result_summary=model.result_summary,
        status=model.status,
        error_summary=model.error_summary,
        latency_ms=model.latency_ms,
        created_at=ensure_utc(model.created_at),
        finished_at=optional_utc(model.finished_at),
    )
