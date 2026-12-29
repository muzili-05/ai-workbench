"""Stage 3 chat sessions/messages, prompts, skills, MCP connections, tool audits, and user feedback.

Revision ID: 20260103_0003
Revises: 20260102_0002
Create Date: 2026-01-03 00:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20260103_0003"
down_revision: str | Sequence[str] | None = "20260102_0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "chat_sessions",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column(
            "owner_user_id",
            sa.String(length=64),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("domain_id", sa.String(length=64), nullable=False, server_default="core"),
        sa.Column("memory_mode", sa.String(length=32), nullable=False, server_default="auto_70"),
        sa.Column("summary_text", sa.Text(), nullable=False, server_default=""),
        sa.Column("summarized_until_seq", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("context_window_tokens", sa.Integer(), nullable=False, server_default="64000"),
        sa.Column("estimated_context_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("system_prompt_id", sa.String(length=64), nullable=True),
        sa.Column("skill_ids_json", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_chat_sessions_owner_updated",
        "chat_sessions",
        ["owner_user_id", "updated_at"],
    )

    op.create_table(
        "chat_messages",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column(
            "session_id",
            sa.String(length=64),
            sa.ForeignKey("chat_sessions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "owner_user_id",
            sa.String(length=64),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("role", sa.String(length=32), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("reasoning", sa.Text(), nullable=True),
        sa.Column("tool_calls_json", sa.JSON(), nullable=False),
        sa.Column("citations_json", sa.JSON(), nullable=False),
        sa.Column("token_estimate", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("session_id", "sequence", name="uq_chat_messages_session_seq"),
    )
    op.create_index("ix_chat_messages_session_seq", "chat_messages", ["session_id", "sequence"])
    op.create_index("ix_chat_messages_owner", "chat_messages", ["owner_user_id", "session_id"])

    op.create_table(
        "chat_prompts",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column(
            "owner_user_id",
            sa.String(length=64),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("label", sa.String(length=120), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("is_default", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_chat_prompts_owner", "chat_prompts", ["owner_user_id", "created_at"])

    op.create_table(
        "chat_skills",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column(
            "owner_user_id",
            sa.String(length=64),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("filename", sa.String(length=120), nullable=False),
        sa.Column("description", sa.String(length=1024), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("owner_user_id", "name", name="uq_chat_skills_owner_name"),
    )
    op.create_index("ix_chat_skills_owner", "chat_skills", ["owner_user_id", "created_at"])

    op.create_table(
        "mcp_connections",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column(
            "owner_user_id",
            sa.String(length=64),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("transport", sa.String(length=32), nullable=False),
        sa.Column("url", sa.String(length=512), nullable=False),
        sa.Column("headers_json", sa.JSON(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("timeout_seconds", sa.Integer(), nullable=False, server_default="15"),
        sa.Column("retries", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("last_check_ok", sa.Boolean(), nullable=True),
        sa.Column("last_check_error", sa.String(length=500), nullable=True),
        sa.Column("last_check_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("discovered_tools_json", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("owner_user_id", "name", name="uq_mcp_connections_owner_name"),
    )
    op.create_index("ix_mcp_connections_owner", "mcp_connections", ["owner_user_id", "created_at"])

    op.create_table(
        "tool_call_audits",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column(
            "owner_user_id",
            sa.String(length=64),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "session_id",
            sa.String(length=64),
            sa.ForeignKey("chat_sessions.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "job_id",
            sa.String(length=64),
            sa.ForeignKey("background_jobs.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("tool_name", sa.String(length=128), nullable=False),
        sa.Column("server_name", sa.String(length=120), nullable=True),
        sa.Column("arguments_summary", sa.Text(), nullable=False),
        sa.Column("result_summary", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("error_summary", sa.String(length=500), nullable=True),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_tool_call_audits_owner_created",
        "tool_call_audits",
        ["owner_user_id", "created_at"],
    )
    op.create_index(
        "ix_tool_call_audits_session",
        "tool_call_audits",
        ["session_id", "created_at"],
    )

    op.create_table(
        "user_feedback",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column(
            "owner_user_id",
            sa.String(length=64),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("target_type", sa.String(length=32), nullable=False),
        sa.Column("target_id", sa.String(length=128), nullable=False),
        sa.Column("rating", sa.String(length=16), nullable=False),
        sa.Column("issue_type", sa.String(length=64), nullable=True),
        sa.Column("comment", sa.String(length=2000), nullable=True),
        sa.Column("correction", sa.String(length=4000), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "owner_user_id",
            "target_type",
            "target_id",
            name="uq_user_feedback_owner_target",
        ),
    )
    op.create_index(
        "ix_user_feedback_owner_type",
        "user_feedback",
        ["owner_user_id", "target_type", "target_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_user_feedback_owner_type", table_name="user_feedback")
    op.drop_table("user_feedback")
    op.drop_index("ix_tool_call_audits_session", table_name="tool_call_audits")
    op.drop_index("ix_tool_call_audits_owner_created", table_name="tool_call_audits")
    op.drop_table("tool_call_audits")
    op.drop_index("ix_mcp_connections_owner", table_name="mcp_connections")
    op.drop_table("mcp_connections")
    op.drop_index("ix_chat_skills_owner", table_name="chat_skills")
    op.drop_table("chat_skills")
    op.drop_index("ix_chat_prompts_owner", table_name="chat_prompts")
    op.drop_table("chat_prompts")
    op.drop_index("ix_chat_messages_owner", table_name="chat_messages")
    op.drop_index("ix_chat_messages_session_seq", table_name="chat_messages")
    op.drop_table("chat_messages")
    op.drop_index("ix_chat_sessions_owner_updated", table_name="chat_sessions")
    op.drop_table("chat_sessions")
