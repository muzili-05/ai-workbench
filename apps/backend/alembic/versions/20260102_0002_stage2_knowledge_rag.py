"""Stage 2 knowledge bases, separated document content, versioned chunks, and SQLite FTS5.

Revision ID: 20260102_0002
Revises: 20260101_0001
Create Date: 2026-01-02 00:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20260102_0002"
down_revision: str | Sequence[str] | None = "20260101_0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "knowledge_bases",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column(
            "owner_user_id",
            sa.String(length=64),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("domain", sa.String(length=64), nullable=False, server_default="core"),
        sa.Column("description", sa.String(length=500), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_knowledge_bases_owner",
        "knowledge_bases",
        ["owner_user_id", "created_at"],
    )

    op.create_table(
        "documents",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column(
            "knowledge_base_id",
            sa.String(length=64),
            sa.ForeignKey("knowledge_bases.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "owner_user_id",
            sa.String(length=64),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("filename", sa.String(length=255), nullable=False),
        sa.Column("format", sa.String(length=32), nullable=False),
        sa.Column("mime_type", sa.String(length=128), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("content_hash", sa.String(length=128), nullable=False),
        sa.Column("parser_track", sa.String(length=32), nullable=False),
        sa.Column("parser_name", sa.String(length=64), nullable=False),
        sa.Column("page_count", sa.Integer(), nullable=True),
        sa.Column("character_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("chunk_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="ready"),
        sa.Column("index_status", sa.String(length=32), nullable=False, server_default="pending"),
        sa.Column("active_index_version", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("indexed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(length=1000), nullable=True),
        sa.Column("raw_blob_path", sa.String(length=512), nullable=False),
        sa.Column("chunking_json", sa.JSON(), nullable=False),
        sa.Column("metadata_json", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_documents_owner_kb_status",
        "documents",
        ["owner_user_id", "knowledge_base_id", "status", "created_at"],
    )
    op.create_index(
        "ix_documents_owner_kb_hash",
        "documents",
        ["owner_user_id", "knowledge_base_id", "content_hash"],
    )

    op.create_table(
        "document_contents",
        sa.Column(
            "document_id",
            sa.String(length=64),
            sa.ForeignKey("documents.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "owner_user_id",
            sa.String(length=64),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("extracted_text", sa.Text(), nullable=False),
        sa.Column("sections_json", sa.JSON(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "document_chunks",
        sa.Column("seq_id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("id", sa.String(length=128), nullable=False),
        sa.Column(
            "document_id",
            sa.String(length=64),
            sa.ForeignKey("documents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "knowledge_base_id",
            sa.String(length=64),
            sa.ForeignKey("knowledge_bases.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "owner_user_id",
            sa.String(length=64),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("index_version", sa.Integer(), nullable=False),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("search_tokens", sa.Text(), nullable=False),
        sa.Column("heading_path", sa.String(length=512), nullable=True),
        sa.Column("page_number", sa.Integer(), nullable=True),
        sa.Column("char_start", sa.Integer(), nullable=False),
        sa.Column("char_end", sa.Integer(), nullable=False),
        sa.Column("character_count", sa.Integer(), nullable=False),
        sa.Column("metadata_json", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_document_chunks_id", "document_chunks", ["id"], unique=True)
    op.create_index(
        "ix_document_chunks_doc_ver",
        "document_chunks",
        ["document_id", "index_version", "chunk_index"],
    )
    op.create_index(
        "ix_document_chunks_owner_kb",
        "document_chunks",
        ["owner_user_id", "knowledge_base_id", "document_id"],
    )

    if op.get_context().dialect.name == "sqlite":
        op.execute(
            """
            CREATE VIRTUAL TABLE document_chunks_fts USING fts5(
                search_tokens,
                content='document_chunks',
                content_rowid='seq_id',
                tokenize='unicode61'
            )
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_document_chunks_ai AFTER INSERT ON document_chunks BEGIN
                INSERT INTO document_chunks_fts(rowid, search_tokens)
                VALUES (new.seq_id, new.search_tokens);
            END
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_document_chunks_ad AFTER DELETE ON document_chunks BEGIN
                INSERT INTO document_chunks_fts(document_chunks_fts, rowid, search_tokens)
                VALUES ('delete', old.seq_id, old.search_tokens);
            END
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_document_chunks_au
            AFTER UPDATE OF search_tokens ON document_chunks BEGIN
                INSERT INTO document_chunks_fts(document_chunks_fts, rowid, search_tokens)
                VALUES ('delete', old.seq_id, old.search_tokens);
                INSERT INTO document_chunks_fts(rowid, search_tokens)
                VALUES (new.seq_id, new.search_tokens);
            END
            """
        )


def downgrade() -> None:
    if op.get_context().dialect.name == "sqlite":
        op.execute("DROP TRIGGER IF EXISTS trg_document_chunks_au")
        op.execute("DROP TRIGGER IF EXISTS trg_document_chunks_ad")
        op.execute("DROP TRIGGER IF EXISTS trg_document_chunks_ai")
        op.execute("DROP TABLE IF EXISTS document_chunks_fts")

    op.drop_index("ix_document_chunks_owner_kb", table_name="document_chunks")
    op.drop_index("ix_document_chunks_doc_ver", table_name="document_chunks")
    op.drop_index("ix_document_chunks_id", table_name="document_chunks")
    op.drop_table("document_chunks")
    op.drop_table("document_contents")
    op.drop_index("ix_documents_owner_kb_hash", table_name="documents")
    op.drop_index("ix_documents_owner_kb_status", table_name="documents")
    op.drop_table("documents")
    op.drop_index("ix_knowledge_bases_owner", table_name="knowledge_bases")
    op.drop_table("knowledge_bases")
