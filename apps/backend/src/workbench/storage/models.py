"""SQLAlchemy 2.0 ORM models for Workbench platform and Stage 2 knowledge/RAG."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def optional_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return ensure_utc(value)


class Base(DeclarativeBase):
    """Base declarative class for all Workbench ORM models."""


class UserModel(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    email: Mapped[str] = mapped_column(sa.String(255), nullable=False, unique=True, index=True)
    display_name: Mapped[str] = mapped_column(sa.String(120), nullable=False)
    password_hash: Mapped[str] = mapped_column(sa.String(512), nullable=False)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)


class AuthSessionModel(Base):
    __tablename__ = "auth_sessions"
    __table_args__ = (
        sa.Index("ix_auth_sessions_owner_active", "owner_user_id", "revoked_at", "expires_at"),
    )

    id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(
        sa.String(64),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    token_hash: Mapped[str] = mapped_column(sa.String(128), nullable=False, unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)


class BackgroundJobModel(Base):
    __tablename__ = "background_jobs"
    __table_args__ = (
        sa.Index("ix_background_jobs_owner", "owner_user_id", "created_at"),
        sa.Index("ix_background_jobs_claim", "status", "next_run_at", "created_at"),
        sa.Index("ix_background_jobs_lease", "status", "lease_expires_at"),
    )

    id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(
        sa.String(64),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    job_type: Mapped[str] = mapped_column(sa.String(80), nullable=False)
    resource_id: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    status: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    attempt: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=3)
    lease_owner: Mapped[str | None] = mapped_column(sa.String(128), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True), nullable=True
    )
    next_run_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    cancel_requested: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False)
    request_id: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    payload_json: Mapped[dict[str, Any]] = mapped_column(sa.JSON, nullable=False, default=dict)
    result_json: Mapped[dict[str, Any] | None] = mapped_column(sa.JSON, nullable=True)
    error_message: Mapped[str | None] = mapped_column(sa.String(1000), nullable=True)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)


class BackgroundJobEventModel(Base):
    __tablename__ = "background_job_events"
    __table_args__ = (
        sa.UniqueConstraint("job_id", "sequence", name="uq_background_job_events_job_seq"),
        sa.Index("ix_background_job_events_job_seq", "job_id", "sequence"),
    )

    id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    job_id: Mapped[str] = mapped_column(
        sa.String(64),
        sa.ForeignKey("background_jobs.id", ondelete="CASCADE"),
        nullable=False,
    )
    owner_user_id: Mapped[str] = mapped_column(
        sa.String(64),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    sequence: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    event_type: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(sa.JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)


class KnowledgeBaseModel(Base):
    __tablename__ = "knowledge_bases"
    __table_args__ = (sa.Index("ix_knowledge_bases_owner", "owner_user_id", "created_at"),)

    id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(
        sa.String(64),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(sa.String(120), nullable=False)
    domain: Mapped[str] = mapped_column(sa.String(64), nullable=False, default="core")
    description: Mapped[str] = mapped_column(sa.String(500), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)


class DocumentModel(Base):
    """Lightweight document metadata row — full extracted text is stored in DocumentContentModel."""

    __tablename__ = "documents"
    __table_args__ = (
        sa.Index(
            "ix_documents_owner_kb_status",
            "owner_user_id",
            "knowledge_base_id",
            "status",
            "created_at",
        ),
        sa.Index(
            "ix_documents_owner_kb_hash",
            "owner_user_id",
            "knowledge_base_id",
            "content_hash",
        ),
    )

    id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    knowledge_base_id: Mapped[str] = mapped_column(
        sa.String(64),
        sa.ForeignKey("knowledge_bases.id", ondelete="CASCADE"),
        nullable=False,
    )
    owner_user_id: Mapped[str] = mapped_column(
        sa.String(64),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    filename: Mapped[str] = mapped_column(sa.String(255), nullable=False)
    format: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    mime_type: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    size_bytes: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    content_hash: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    parser_track: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    parser_name: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    page_count: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    character_count: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    chunk_count: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(sa.String(32), nullable=False, default="ready")
    index_status: Mapped[str] = mapped_column(sa.String(32), nullable=False, default="pending")
    active_index_version: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    indexed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(sa.String(1000), nullable=True)
    raw_blob_path: Mapped[str] = mapped_column(sa.String(512), nullable=False)
    chunking_json: Mapped[dict[str, Any]] = mapped_column(sa.JSON, nullable=False, default=dict)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(sa.JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    deleted_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)


class DocumentContentModel(Base):
    """Separated full extracted text and parsed structural sections for on-demand reads."""

    __tablename__ = "document_contents"

    document_id: Mapped[str] = mapped_column(
        sa.String(64),
        sa.ForeignKey("documents.id", ondelete="CASCADE"),
        primary_key=True,
    )
    owner_user_id: Mapped[str] = mapped_column(
        sa.String(64),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    extracted_text: Mapped[str] = mapped_column(sa.Text, nullable=False)
    sections_json: Mapped[list[dict[str, Any]]] = mapped_column(
        sa.JSON, nullable=False, default=list
    )
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)


class DocumentChunkModel(Base):
    """Canonical versioned chunks synchronized with SQLite FTS5 and Milvus."""

    __tablename__ = "document_chunks"
    __table_args__ = (
        sa.Index("ix_document_chunks_doc_ver", "document_id", "index_version", "chunk_index"),
        sa.Index(
            "ix_document_chunks_owner_kb",
            "owner_user_id",
            "knowledge_base_id",
            "document_id",
        ),
    )

    seq_id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=True)
    id: Mapped[str] = mapped_column(sa.String(128), nullable=False, unique=True, index=True)
    document_id: Mapped[str] = mapped_column(
        sa.String(64),
        sa.ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    knowledge_base_id: Mapped[str] = mapped_column(
        sa.String(64),
        sa.ForeignKey("knowledge_bases.id", ondelete="CASCADE"),
        nullable=False,
    )
    owner_user_id: Mapped[str] = mapped_column(
        sa.String(64),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    index_version: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    chunk_index: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    content: Mapped[str] = mapped_column(sa.Text, nullable=False)
    search_tokens: Mapped[str] = mapped_column(sa.Text, nullable=False)
    heading_path: Mapped[str | None] = mapped_column(sa.String(512), nullable=True)
    page_number: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    char_start: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    char_end: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    character_count: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(sa.JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)


class ChatSessionModel(Base):
    __tablename__ = "chat_sessions"
    __table_args__ = (sa.Index("ix_chat_sessions_owner_updated", "owner_user_id", "updated_at"),)

    id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(
        sa.String(64),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    title: Mapped[str] = mapped_column(sa.String(200), nullable=False)
    domain_id: Mapped[str] = mapped_column(sa.String(64), nullable=False, default="core")
    memory_mode: Mapped[str] = mapped_column(sa.String(32), nullable=False, default="auto_70")
    summary_text: Mapped[str] = mapped_column(sa.Text, nullable=False, default="")
    summarized_until_seq: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    context_window_tokens: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=64000)
    estimated_context_tokens: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    system_prompt_id: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    skill_ids_json: Mapped[list[str]] = mapped_column(sa.JSON, nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)


class ChatMessageModel(Base):
    __tablename__ = "chat_messages"
    __table_args__ = (
        sa.UniqueConstraint("session_id", "sequence", name="uq_chat_messages_session_seq"),
        sa.Index("ix_chat_messages_session_seq", "session_id", "sequence"),
        sa.Index("ix_chat_messages_owner", "owner_user_id", "session_id"),
    )

    id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        sa.String(64),
        sa.ForeignKey("chat_sessions.id", ondelete="CASCADE"),
        nullable=False,
    )
    owner_user_id: Mapped[str] = mapped_column(
        sa.String(64),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    sequence: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    role: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    content: Mapped[str] = mapped_column(sa.Text, nullable=False)
    reasoning: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    tool_calls_json: Mapped[list[dict[str, Any]]] = mapped_column(
        sa.JSON, nullable=False, default=list
    )
    citations_json: Mapped[list[dict[str, Any]]] = mapped_column(
        sa.JSON, nullable=False, default=list
    )
    token_estimate: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)


class ChatPromptModel(Base):
    __tablename__ = "chat_prompts"
    __table_args__ = (sa.Index("ix_chat_prompts_owner", "owner_user_id", "created_at"),)

    id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(
        sa.String(64),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    label: Mapped[str] = mapped_column(sa.String(120), nullable=False)
    content: Mapped[str] = mapped_column(sa.Text, nullable=False)
    is_default: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)


class ChatSkillModel(Base):
    __tablename__ = "chat_skills"
    __table_args__ = (
        sa.UniqueConstraint("owner_user_id", "name", name="uq_chat_skills_owner_name"),
        sa.Index("ix_chat_skills_owner", "owner_user_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(
        sa.String(64),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    filename: Mapped[str] = mapped_column(sa.String(120), nullable=False)
    description: Mapped[str] = mapped_column(sa.String(1024), nullable=False)
    content: Mapped[str] = mapped_column(sa.Text, nullable=False)
    size_bytes: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)


class McpConnectionModel(Base):
    __tablename__ = "mcp_connections"
    __table_args__ = (
        sa.UniqueConstraint("owner_user_id", "name", name="uq_mcp_connections_owner_name"),
        sa.Index("ix_mcp_connections_owner", "owner_user_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(
        sa.String(64),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(sa.String(120), nullable=False)
    transport: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    url: Mapped[str] = mapped_column(sa.String(512), nullable=False)
    headers_json: Mapped[dict[str, str]] = mapped_column(sa.JSON, nullable=False, default=dict)
    enabled: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=True)
    timeout_seconds: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=15)
    retries: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=1)
    last_check_ok: Mapped[bool | None] = mapped_column(sa.Boolean, nullable=True)
    last_check_error: Mapped[str | None] = mapped_column(sa.String(500), nullable=True)
    last_check_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True), nullable=True
    )
    discovered_tools_json: Mapped[list[dict[str, Any]]] = mapped_column(
        sa.JSON, nullable=False, default=list
    )
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)


class ToolCallAuditModel(Base):
    __tablename__ = "tool_call_audits"
    __table_args__ = (
        sa.Index("ix_tool_call_audits_owner_created", "owner_user_id", "created_at"),
        sa.Index("ix_tool_call_audits_session", "session_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(
        sa.String(64),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    session_id: Mapped[str | None] = mapped_column(
        sa.String(64),
        sa.ForeignKey("chat_sessions.id", ondelete="SET NULL"),
        nullable=True,
    )
    job_id: Mapped[str | None] = mapped_column(
        sa.String(64),
        sa.ForeignKey("background_jobs.id", ondelete="SET NULL"),
        nullable=True,
    )
    tool_name: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    server_name: Mapped[str | None] = mapped_column(sa.String(120), nullable=True)
    arguments_summary: Mapped[str] = mapped_column(sa.Text, nullable=False)
    result_summary: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    status: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    error_summary: Mapped[str | None] = mapped_column(sa.String(500), nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)


class UserFeedbackModel(Base):
    __tablename__ = "user_feedback"
    __table_args__ = (
        sa.UniqueConstraint(
            "owner_user_id",
            "target_type",
            "target_id",
            name="uq_user_feedback_owner_target",
        ),
        sa.Index("ix_user_feedback_owner_type", "owner_user_id", "target_type", "target_id"),
    )

    id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(
        sa.String(64),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    target_type: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    target_id: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    rating: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    issue_type: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    comment: Mapped[str | None] = mapped_column(sa.String(2000), nullable=True)
    correction: Mapped[str | None] = mapped_column(sa.String(4000), nullable=True)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)


class WorkflowRunModel(Base):
    __tablename__ = "workflow_runs"
    __table_args__ = (
        sa.Index("ix_workflow_runs_owner_created", "owner_user_id", "created_at"),
        sa.Index("ix_workflow_runs_owner_domain", "owner_user_id", "domain_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(
        sa.String(64),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    domain_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    workflow_type: Mapped[str] = mapped_column(sa.String(80), nullable=False)
    thread_id: Mapped[str] = mapped_column(sa.String(128), nullable=False, unique=True, index=True)
    job_id: Mapped[str | None] = mapped_column(
        sa.String(64),
        sa.ForeignKey("background_jobs.id", ondelete="SET NULL"),
        nullable=True,
    )
    status: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    title: Mapped[str] = mapped_column(sa.String(200), nullable=False)
    input_json: Mapped[dict[str, Any]] = mapped_column(sa.JSON, nullable=False, default=dict)
    plan_json: Mapped[list[dict[str, Any]]] = mapped_column(sa.JSON, nullable=False, default=list)
    interrupt_payload_json: Mapped[dict[str, Any] | None] = mapped_column(sa.JSON, nullable=True)
    output_json: Mapped[dict[str, Any] | None] = mapped_column(sa.JSON, nullable=True)
    error_message: Mapped[str | None] = mapped_column(sa.String(1000), nullable=True)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)


class WorkflowStepModel(Base):
    __tablename__ = "workflow_steps"
    __table_args__ = (sa.Index("ix_workflow_steps_run_idx", "run_id", "step_index"),)

    id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    run_id: Mapped[str] = mapped_column(
        sa.String(64),
        sa.ForeignKey("workflow_runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    owner_user_id: Mapped[str] = mapped_column(
        sa.String(64),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    step_index: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    node_name: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    title: Mapped[str] = mapped_column(sa.String(200), nullable=False)
    status: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    tool_name: Mapped[str | None] = mapped_column(sa.String(128), nullable=True)
    input_json: Mapped[dict[str, Any]] = mapped_column(sa.JSON, nullable=False, default=dict)
    output_json: Mapped[dict[str, Any]] = mapped_column(sa.JSON, nullable=False, default=dict)
    latency_ms: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)


class WorkflowEvidenceModel(Base):
    __tablename__ = "workflow_evidence"
    __table_args__ = (sa.Index("ix_workflow_evidence_run_created", "run_id", "created_at"),)

    id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    run_id: Mapped[str] = mapped_column(
        sa.String(64),
        sa.ForeignKey("workflow_runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    owner_user_id: Mapped[str] = mapped_column(
        sa.String(64),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    step_id: Mapped[str | None] = mapped_column(
        sa.String(64),
        sa.ForeignKey("workflow_steps.id", ondelete="SET NULL"),
        nullable=True,
    )
    source_type: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    title: Mapped[str] = mapped_column(sa.String(240), nullable=False)
    summary: Mapped[str] = mapped_column(sa.Text, nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(sa.JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)


class WorkflowReportModel(Base):
    __tablename__ = "workflow_reports"
    __table_args__ = (
        sa.UniqueConstraint("run_id", name="uq_workflow_reports_run_id"),
        sa.Index("ix_workflow_reports_owner_created", "owner_user_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    run_id: Mapped[str] = mapped_column(
        sa.String(64),
        sa.ForeignKey("workflow_runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    owner_user_id: Mapped[str] = mapped_column(
        sa.String(64),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    title: Mapped[str] = mapped_column(sa.String(240), nullable=False)
    markdown_content: Mapped[str] = mapped_column(sa.Text, nullable=False)
    structured_json: Mapped[dict[str, Any]] = mapped_column(sa.JSON, nullable=False, default=dict)
    saved_document_id: Mapped[str | None] = mapped_column(
        sa.String(64),
        sa.ForeignKey("documents.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
