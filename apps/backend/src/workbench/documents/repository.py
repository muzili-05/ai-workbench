"""Owner-scoped repository for knowledge bases, separated document content, and FTS5 BM25."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol, cast

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from workbench.documents.chunking import ChunkingConfig, DocumentChunkDraft
from workbench.documents.parser import ParsedSection
from workbench.documents.tokenizer import build_fts5_match_query, tokenize_for_bm25
from workbench.storage.models import (
    DocumentChunkModel,
    DocumentContentModel,
    DocumentModel,
    KnowledgeBaseModel,
    ensure_utc,
    optional_utc,
)


@dataclass(frozen=True, slots=True)
class KnowledgeBaseRecord:
    id: str
    owner_user_id: str
    name: str
    domain: str
    description: str
    created_at: datetime
    updated_at: datetime
    document_count: int = 0


@dataclass(frozen=True, slots=True)
class DocumentRecord:
    id: str
    knowledge_base_id: str
    owner_user_id: str
    filename: str
    format: str
    mime_type: str
    size_bytes: int
    content_hash: str
    parser_track: str
    parser_name: str
    page_count: int | None
    character_count: int
    chunk_count: int
    status: str
    index_status: str
    active_index_version: int
    indexed_at: datetime | None
    last_error: str | None
    raw_blob_path: str
    chunking: ChunkingConfig
    metadata: dict[str, Any]
    created_at: datetime
    updated_at: datetime
    deleted_at: datetime | None

    @property
    def knowledge_type(self) -> str:
        raw = self.metadata.get("knowledgeType", "document")
        return str(raw) if raw else "document"


@dataclass(frozen=True, slots=True)
class DocumentContentRecord:
    document_id: str
    owner_user_id: str
    extracted_text: str
    sections: tuple[ParsedSection, ...]
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class LexicalSearchHit:
    chunk_id: str
    document_id: str
    knowledge_base_id: str
    owner_user_id: str
    index_version: int
    chunk_index: int
    content: str
    heading_path: str | None
    page_number: int | None
    char_start: int
    char_end: int
    filename: str
    knowledge_type: str
    bm25_score: float
    metadata: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ActiveDocumentInfo:
    document_id: str
    knowledge_base_id: str
    filename: str
    active_index_version: int
    knowledge_type: str


class KnowledgeRepository(Protocol):
    async def ensure_default_kb(
        self,
        *,
        owner_user_id: str,
        now: datetime,
    ) -> KnowledgeBaseRecord: ...

    async def create_kb(
        self,
        *,
        kb_id: str,
        owner_user_id: str,
        name: str,
        domain: str,
        description: str,
        now: datetime,
    ) -> KnowledgeBaseRecord: ...

    async def list_kbs(self, *, owner_user_id: str) -> list[KnowledgeBaseRecord]: ...

    async def get_kb(
        self,
        *,
        owner_user_id: str,
        kb_id: str,
    ) -> KnowledgeBaseRecord | None: ...

    async def delete_kb(
        self,
        *,
        owner_user_id: str,
        kb_id: str,
        session: AsyncSession | None = None,
    ) -> list[DocumentRecord]: ...

    async def find_active_by_hash(
        self,
        *,
        owner_user_id: str,
        kb_id: str,
        content_hash: str,
        session: AsyncSession | None = None,
    ) -> DocumentRecord | None: ...

    async def create_document_with_content(
        self,
        *,
        doc_id: str,
        kb_id: str,
        owner_user_id: str,
        filename: str,
        doc_format: str,
        mime_type: str,
        size_bytes: int,
        content_hash: str,
        parser_track: str,
        parser_name: str,
        page_count: int | None,
        extracted_text: str,
        sections: Sequence[ParsedSection],
        raw_blob_path: str,
        chunking: ChunkingConfig,
        metadata: Mapping[str, Any],
        now: datetime,
        session: AsyncSession | None = None,
    ) -> DocumentRecord: ...

    async def list_documents(
        self,
        *,
        owner_user_id: str,
        kb_id: str,
        index_status: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[DocumentRecord], int]: ...

    async def get_document(
        self,
        *,
        owner_user_id: str,
        doc_id: str,
        kb_id: str | None = None,
        include_deleted: bool = False,
        session: AsyncSession | None = None,
    ) -> DocumentRecord | None: ...

    async def get_document_content(
        self,
        *,
        owner_user_id: str,
        doc_id: str,
    ) -> DocumentContentRecord | None: ...

    async def soft_delete_document(
        self,
        *,
        owner_user_id: str,
        doc_id: str,
        kb_id: str | None = None,
        now: datetime,
        session: AsyncSession | None = None,
    ) -> DocumentRecord | None: ...

    async def update_index_status(
        self,
        *,
        owner_user_id: str,
        doc_id: str,
        index_status: str,
        last_error: str | None,
        now: datetime,
        session: AsyncSession | None = None,
    ) -> DocumentRecord | None: ...

    async def commit_indexed_chunks(
        self,
        *,
        owner_user_id: str,
        doc_id: str,
        kb_id: str,
        index_version: int,
        drafts: Sequence[DocumentChunkDraft],
        knowledge_type: str,
        now: datetime,
    ) -> DocumentRecord | None: ...

    async def get_active_document_versions(
        self,
        *,
        owner_user_id: str,
        document_ids: Sequence[str],
    ) -> dict[str, ActiveDocumentInfo]: ...

    async def search_lexical_bm25(
        self,
        *,
        owner_user_id: str,
        query: str,
        knowledge_base_ids: Sequence[str] | None = None,
        document_ids: Sequence[str] | None = None,
        knowledge_types: Sequence[str] | None = None,
        limit: int = 30,
    ) -> list[LexicalSearchHit]: ...


class SqlAlchemyKnowledgeRepository:
    """Async SQLAlchemy implementation with strict owner isolation and SQLite FTS5 BM25."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def ensure_default_kb(
        self,
        *,
        owner_user_id: str,
        now: datetime,
    ) -> KnowledgeBaseRecord:
        default_id = f"kb_{owner_user_id}"
        existing = await self.get_kb(owner_user_id=owner_user_id, kb_id=default_id)
        if existing is not None:
            return existing
        async with self._session_factory() as session:
            row = await session.get(KnowledgeBaseModel, default_id)
            if row is None:
                row = KnowledgeBaseModel(
                    id=default_id,
                    owner_user_id=owner_user_id,
                    name="Personal Knowledge Base",
                    domain="core",
                    description="Default workspace knowledge base.",
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
                await session.commit()
            return _kb_from_model(row, document_count=await self._count_kb_docs(session, row.id))

    async def create_kb(
        self,
        *,
        kb_id: str,
        owner_user_id: str,
        name: str,
        domain: str,
        description: str,
        now: datetime,
    ) -> KnowledgeBaseRecord:
        async with self._session_factory() as session:
            row = KnowledgeBaseModel(
                id=kb_id,
                owner_user_id=owner_user_id,
                name=name,
                domain=domain,
                description=description,
                created_at=now,
                updated_at=now,
            )
            session.add(row)
            await session.commit()
            return _kb_from_model(row, document_count=0)

    async def list_kbs(self, *, owner_user_id: str) -> list[KnowledgeBaseRecord]:
        async with self._session_factory() as session:
            doc_counts = (
                sa.select(
                    DocumentModel.knowledge_base_id.label("kb_id"),
                    sa.func.count(DocumentModel.id).label("doc_count"),
                )
                .where(
                    DocumentModel.owner_user_id == owner_user_id,
                    DocumentModel.status == "ready",
                )
                .group_by(DocumentModel.knowledge_base_id)
                .subquery()
            )
            stmt = (
                sa.select(
                    KnowledgeBaseModel,
                    sa.func.coalesce(doc_counts.c.doc_count, 0),
                )
                .outerjoin(doc_counts, KnowledgeBaseModel.id == doc_counts.c.kb_id)
                .where(KnowledgeBaseModel.owner_user_id == owner_user_id)
                .order_by(KnowledgeBaseModel.created_at.asc(), KnowledgeBaseModel.id.asc())
            )
            rows = (await session.execute(stmt)).all()
            return [_kb_from_model(kb, document_count=int(cnt)) for kb, cnt in rows]

    async def get_kb(
        self,
        *,
        owner_user_id: str,
        kb_id: str,
    ) -> KnowledgeBaseRecord | None:
        async with self._session_factory() as session:
            stmt = sa.select(KnowledgeBaseModel).where(
                KnowledgeBaseModel.id == kb_id,
                KnowledgeBaseModel.owner_user_id == owner_user_id,
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                return None
            count = await self._count_kb_docs(session, kb_id)
            return _kb_from_model(row, document_count=count)

    async def delete_kb(
        self,
        *,
        owner_user_id: str,
        kb_id: str,
        session: AsyncSession | None = None,
    ) -> list[DocumentRecord]:
        if session is not None:
            return await self._delete_kb_in_session(
                session,
                owner_user_id=owner_user_id,
                kb_id=kb_id,
            )
        async with self._session_factory() as owned:
            docs = await self._delete_kb_in_session(owned, owner_user_id=owner_user_id, kb_id=kb_id)
            await owned.commit()
            return docs

    async def _delete_kb_in_session(
        self,
        session: AsyncSession,
        *,
        owner_user_id: str,
        kb_id: str,
    ) -> list[DocumentRecord]:
        kb_stmt = sa.select(KnowledgeBaseModel).where(
            KnowledgeBaseModel.id == kb_id,
            KnowledgeBaseModel.owner_user_id == owner_user_id,
        )
        kb_row = (await session.execute(kb_stmt)).scalar_one_or_none()
        if kb_row is None:
            return []

        docs_stmt = sa.select(DocumentModel).where(
            DocumentModel.knowledge_base_id == kb_id,
            DocumentModel.owner_user_id == owner_user_id,
        )
        doc_rows = (await session.execute(docs_stmt)).scalars().all()
        records = [_doc_from_model(d) for d in doc_rows]

        # Delete chunks explicitly first so SQLite AFTER DELETE FTS5 triggers always fire.
        await session.execute(
            sa.delete(DocumentChunkModel).where(
                DocumentChunkModel.knowledge_base_id == kb_id,
                DocumentChunkModel.owner_user_id == owner_user_id,
            )
        )
        await session.delete(kb_row)
        await session.flush()
        return records

    async def find_active_by_hash(
        self,
        *,
        owner_user_id: str,
        kb_id: str,
        content_hash: str,
        session: AsyncSession | None = None,
    ) -> DocumentRecord | None:
        stmt = sa.select(DocumentModel).where(
            DocumentModel.owner_user_id == owner_user_id,
            DocumentModel.knowledge_base_id == kb_id,
            DocumentModel.content_hash == content_hash,
            DocumentModel.status == "ready",
        )
        if session is not None:
            row = (await session.execute(stmt)).scalar_one_or_none()
            return _doc_from_model(row) if row is not None else None
        async with self._session_factory() as owned:
            row = (await owned.execute(stmt)).scalar_one_or_none()
            return _doc_from_model(row) if row is not None else None

    async def create_document_with_content(
        self,
        *,
        doc_id: str,
        kb_id: str,
        owner_user_id: str,
        filename: str,
        doc_format: str,
        mime_type: str,
        size_bytes: int,
        content_hash: str,
        parser_track: str,
        parser_name: str,
        page_count: int | None,
        extracted_text: str,
        sections: Sequence[ParsedSection],
        raw_blob_path: str,
        chunking: ChunkingConfig,
        metadata: Mapping[str, Any],
        now: datetime,
        session: AsyncSession | None = None,
    ) -> DocumentRecord:
        doc_row = DocumentModel(
            id=doc_id,
            knowledge_base_id=kb_id,
            owner_user_id=owner_user_id,
            filename=filename,
            format=doc_format,
            mime_type=mime_type,
            size_bytes=size_bytes,
            content_hash=content_hash,
            parser_track=parser_track,
            parser_name=parser_name,
            page_count=page_count,
            character_count=len(extracted_text),
            chunk_count=0,
            status="ready",
            index_status="pending",
            active_index_version=0,
            indexed_at=None,
            last_error=None,
            raw_blob_path=raw_blob_path,
            chunking_json=chunking.to_dict(),
            metadata_json=dict(metadata),
            created_at=now,
            updated_at=now,
            deleted_at=None,
        )
        content_row = DocumentContentModel(
            document_id=doc_id,
            owner_user_id=owner_user_id,
            extracted_text=extracted_text,
            sections_json=[sec.to_dict() for sec in sections],
            updated_at=now,
        )
        if session is not None:
            session.add(doc_row)
            await session.flush()
            session.add(content_row)
            await session.flush()
            return _doc_from_model(doc_row)

        async with self._session_factory() as owned:
            owned.add(doc_row)
            await owned.flush()
            owned.add(content_row)
            await owned.commit()
            return _doc_from_model(doc_row)

    async def list_documents(
        self,
        *,
        owner_user_id: str,
        kb_id: str,
        index_status: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[DocumentRecord], int]:
        """List lightweight document metadata rows only (never touches document_contents)."""
        conditions = [
            DocumentModel.owner_user_id == owner_user_id,
            DocumentModel.knowledge_base_id == kb_id,
            DocumentModel.status == "ready",
        ]
        if index_status is not None:
            conditions.append(DocumentModel.index_status == index_status)

        async with self._session_factory() as session:
            total = int(
                (
                    await session.execute(
                        sa.select(sa.func.count()).select_from(DocumentModel).where(*conditions)
                    )
                ).scalar_one()
            )
            stmt = (
                sa.select(DocumentModel)
                .where(*conditions)
                .order_by(DocumentModel.created_at.desc(), DocumentModel.id.asc())
                .limit(limit)
                .offset(offset)
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [_doc_from_model(r) for r in rows], total

    async def get_document(
        self,
        *,
        owner_user_id: str,
        doc_id: str,
        kb_id: str | None = None,
        include_deleted: bool = False,
        session: AsyncSession | None = None,
    ) -> DocumentRecord | None:
        conditions = [
            DocumentModel.id == doc_id,
            DocumentModel.owner_user_id == owner_user_id,
        ]
        if kb_id is not None:
            conditions.append(DocumentModel.knowledge_base_id == kb_id)
        if not include_deleted:
            conditions.append(DocumentModel.status == "ready")
        stmt = sa.select(DocumentModel).where(*conditions)
        if session is not None:
            row = (await session.execute(stmt)).scalar_one_or_none()
            return _doc_from_model(row) if row is not None else None
        async with self._session_factory() as owned:
            row = (await owned.execute(stmt)).scalar_one_or_none()
            return _doc_from_model(row) if row is not None else None

    async def get_document_content(
        self,
        *,
        owner_user_id: str,
        doc_id: str,
    ) -> DocumentContentRecord | None:
        async with self._session_factory() as session:
            stmt = (
                sa.select(DocumentContentModel)
                .join(DocumentModel, DocumentModel.id == DocumentContentModel.document_id)
                .where(
                    DocumentContentModel.document_id == doc_id,
                    DocumentContentModel.owner_user_id == owner_user_id,
                    DocumentModel.status == "ready",
                )
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                return None
            sections = tuple(
                ParsedSection.from_dict(item, fallback_index=idx)
                for idx, item in enumerate(row.sections_json or [])
            )
            return DocumentContentRecord(
                document_id=row.document_id,
                owner_user_id=row.owner_user_id,
                extracted_text=row.extracted_text,
                sections=sections,
                updated_at=ensure_utc(row.updated_at),
            )

    async def soft_delete_document(
        self,
        *,
        owner_user_id: str,
        doc_id: str,
        kb_id: str | None = None,
        now: datetime,
        session: AsyncSession | None = None,
    ) -> DocumentRecord | None:
        if session is not None:
            return await self._soft_delete_in_session(
                session,
                owner_user_id=owner_user_id,
                doc_id=doc_id,
                kb_id=kb_id,
                now=now,
            )
        async with self._session_factory() as owned:
            deleted = await self._soft_delete_in_session(
                owned,
                owner_user_id=owner_user_id,
                doc_id=doc_id,
                kb_id=kb_id,
                now=now,
            )
            await owned.commit()
            return deleted

    async def _soft_delete_in_session(
        self,
        session: AsyncSession,
        *,
        owner_user_id: str,
        doc_id: str,
        kb_id: str | None,
        now: datetime,
    ) -> DocumentRecord | None:
        conditions = [
            DocumentModel.id == doc_id,
            DocumentModel.owner_user_id == owner_user_id,
            DocumentModel.status == "ready",
        ]
        if kb_id is not None:
            conditions.append(DocumentModel.knowledge_base_id == kb_id)
        row = (
            await session.execute(sa.select(DocumentModel).where(*conditions))
        ).scalar_one_or_none()
        if row is None:
            return None

        # Explicitly remove SQL chunks so FTS5 triggers remove all lexical postings immediately.
        await session.execute(
            sa.delete(DocumentChunkModel).where(
                DocumentChunkModel.document_id == doc_id,
                DocumentChunkModel.owner_user_id == owner_user_id,
            )
        )
        row.status = "deleted"
        row.deleted_at = now
        row.updated_at = now
        row.chunk_count = 0
        await session.flush()
        return _doc_from_model(row)

    async def update_index_status(
        self,
        *,
        owner_user_id: str,
        doc_id: str,
        index_status: str,
        last_error: str | None,
        now: datetime,
        session: AsyncSession | None = None,
    ) -> DocumentRecord | None:
        if session is not None:
            return await self._update_index_status_in_session(
                session,
                owner_user_id=owner_user_id,
                doc_id=doc_id,
                index_status=index_status,
                last_error=last_error,
                now=now,
            )
        async with self._session_factory() as owned:
            updated = await self._update_index_status_in_session(
                owned,
                owner_user_id=owner_user_id,
                doc_id=doc_id,
                index_status=index_status,
                last_error=last_error,
                now=now,
            )
            await owned.commit()
            return updated

    async def _update_index_status_in_session(
        self,
        session: AsyncSession,
        *,
        owner_user_id: str,
        doc_id: str,
        index_status: str,
        last_error: str | None,
        now: datetime,
    ) -> DocumentRecord | None:
        stmt = sa.select(DocumentModel).where(
            DocumentModel.id == doc_id,
            DocumentModel.owner_user_id == owner_user_id,
            DocumentModel.status == "ready",
        )
        row = (await session.execute(stmt)).scalar_one_or_none()
        if row is None:
            return None
        row.index_status = index_status
        row.last_error = last_error[:1000] if last_error else None
        row.updated_at = now
        await session.flush()
        return _doc_from_model(row)

    async def commit_indexed_chunks(
        self,
        *,
        owner_user_id: str,
        doc_id: str,
        kb_id: str,
        index_version: int,
        drafts: Sequence[DocumentChunkDraft],
        knowledge_type: str,
        now: datetime,
    ) -> DocumentRecord | None:
        """Atomically promote staged chunks to active_index_version if document is still ready."""
        async with self._session_factory() as session:
            stmt = sa.select(DocumentModel).where(
                DocumentModel.id == doc_id,
                DocumentModel.owner_user_id == owner_user_id,
                DocumentModel.status == "ready",
            )
            doc_row = (await session.execute(stmt)).scalar_one_or_none()
            if doc_row is None:
                return None

            # Delete previous chunk versions explicitly (triggers FTS5 delete).
            await session.execute(
                sa.delete(DocumentChunkModel).where(
                    DocumentChunkModel.document_id == doc_id,
                    DocumentChunkModel.owner_user_id == owner_user_id,
                )
            )
            for draft in drafts:
                heading_str = draft.heading_path_str
                chunk_meta = {
                    **draft.metadata,
                    "knowledgeType": knowledge_type,
                    "indexVersion": index_version,
                }
                session.add(
                    DocumentChunkModel(
                        id=build_chunk_id(doc_id, index_version, draft.chunk_index),
                        document_id=doc_id,
                        knowledge_base_id=kb_id,
                        owner_user_id=owner_user_id,
                        index_version=index_version,
                        chunk_index=draft.chunk_index,
                        content=draft.content,
                        search_tokens=tokenize_for_bm25(draft.content, heading_path=heading_str),
                        heading_path=heading_str,
                        page_number=draft.page_number,
                        char_start=draft.char_start,
                        char_end=draft.char_end,
                        character_count=len(draft.content),
                        metadata_json=chunk_meta,
                        created_at=now,
                    )
                )

            doc_row.active_index_version = index_version
            doc_row.chunk_count = len(drafts)
            doc_row.index_status = "indexed"
            doc_row.indexed_at = now
            doc_row.last_error = None
            doc_row.updated_at = now
            await session.commit()
            return _doc_from_model(doc_row)

    async def get_active_document_versions(
        self,
        *,
        owner_user_id: str,
        document_ids: Sequence[str],
    ) -> dict[str, ActiveDocumentInfo]:
        unique_ids = list(dict.fromkeys(document_ids))
        if not unique_ids:
            return {}
        async with self._session_factory() as session:
            stmt = sa.select(
                DocumentModel.id,
                DocumentModel.knowledge_base_id,
                DocumentModel.filename,
                DocumentModel.active_index_version,
                DocumentModel.metadata_json,
            ).where(
                DocumentModel.owner_user_id == owner_user_id,
                DocumentModel.status == "ready",
                DocumentModel.id.in_(unique_ids),
            )
            rows = (await session.execute(stmt)).all()
            result: dict[str, ActiveDocumentInfo] = {}
            for doc_id, kb_id, filename, active_ver, meta in rows:
                ktype = str(meta.get("knowledgeType") or "document") if meta else "document"
                result[str(doc_id)] = ActiveDocumentInfo(
                    document_id=str(doc_id),
                    knowledge_base_id=str(kb_id),
                    filename=str(filename),
                    active_index_version=int(active_ver),
                    knowledge_type=ktype,
                )
            return result

    async def search_lexical_bm25(
        self,
        *,
        owner_user_id: str,
        query: str,
        knowledge_base_ids: Sequence[str] | None = None,
        document_ids: Sequence[str] | None = None,
        knowledge_types: Sequence[str] | None = None,
        limit: int = 30,
    ) -> list[LexicalSearchHit]:
        fts_query = build_fts5_match_query(query)
        if not fts_query:
            return []

        clauses = [
            "document_chunks_fts MATCH :fts_query",
            "d.owner_user_id = :owner_user_id",
            "d.status = 'ready'",
            "c.index_version = d.active_index_version",
        ]
        params: dict[str, Any] = {
            "fts_query": fts_query,
            "owner_user_id": owner_user_id,
            "limit": limit,
        }
        bind_params: list[sa.BindParameter[Any]] = []

        if knowledge_base_ids:
            clauses.append("d.knowledge_base_id IN :kb_ids")
            params["kb_ids"] = list(dict.fromkeys(knowledge_base_ids))
            bind_params.append(sa.bindparam("kb_ids", expanding=True))
        if document_ids:
            clauses.append("d.id IN :doc_ids")
            params["doc_ids"] = list(dict.fromkeys(document_ids))
            bind_params.append(sa.bindparam("doc_ids", expanding=True))
        if knowledge_types:
            clauses.append(
                "COALESCE(json_extract(d.metadata_json, '$.knowledgeType'), 'document') IN :ktypes"
            )
            params["ktypes"] = list(dict.fromkeys(knowledge_types))
            bind_params.append(sa.bindparam("ktypes", expanding=True))

        sql = sa.text(
            f"""
            SELECT
                c.id,
                c.document_id,
                c.knowledge_base_id,
                c.owner_user_id,
                c.index_version,
                c.chunk_index,
                c.content,
                c.heading_path,
                c.page_number,
                c.char_start,
                c.char_end,
                c.metadata_json,
                d.filename,
                d.metadata_json AS doc_metadata_json,
                bm25(document_chunks_fts) AS raw_bm25
            FROM document_chunks_fts
            JOIN document_chunks AS c ON c.seq_id = document_chunks_fts.rowid
            JOIN documents AS d ON d.id = c.document_id
            WHERE {' AND '.join(clauses)}
            ORDER BY bm25(document_chunks_fts) ASC, c.document_id ASC, c.chunk_index ASC
            LIMIT :limit
            """
        )
        if bind_params:
            sql = sql.bindparams(*bind_params)

        async with self._session_factory() as session:
            rows = (await session.execute(sql, params)).mappings().all()

        hits: list[LexicalSearchHit] = []
        for row in rows:
            chunk_meta = _parse_json_dict(row["metadata_json"])
            doc_meta = _parse_json_dict(row["doc_metadata_json"])
            knowledge_type = str(doc_meta.get("knowledgeType") or "document")
            # SQLite FTS5 bm25() returns negative scores where more negative means better match.
            raw_score = float(row["raw_bm25"])
            positive_score = max(-raw_score, 0.0)
            hits.append(
                LexicalSearchHit(
                    chunk_id=str(row["id"]),
                    document_id=str(row["document_id"]),
                    knowledge_base_id=str(row["knowledge_base_id"]),
                    owner_user_id=str(row["owner_user_id"]),
                    index_version=int(row["index_version"]),
                    chunk_index=int(row["chunk_index"]),
                    content=str(row["content"]),
                    heading_path=(
                        str(row["heading_path"]) if row["heading_path"] is not None else None
                    ),
                    page_number=(
                        int(row["page_number"]) if row["page_number"] is not None else None
                    ),
                    char_start=int(row["char_start"]),
                    char_end=int(row["char_end"]),
                    filename=str(row["filename"]),
                    knowledge_type=knowledge_type,
                    bm25_score=positive_score,
                    metadata=chunk_meta,
                )
            )
        return hits

    async def _count_kb_docs(self, session: AsyncSession, kb_id: str) -> int:
        stmt = (
            sa.select(sa.func.count())
            .select_from(DocumentModel)
            .where(
                DocumentModel.knowledge_base_id == kb_id,
                DocumentModel.status == "ready",
            )
        )
        return int((await session.execute(stmt)).scalar_one())


def build_chunk_id(document_id: str, index_version: int, chunk_index: int) -> str:
    """Deterministic versioned chunk ID shared across SQL, FTS5, and Milvus."""
    return f"{document_id}_v{index_version}_c{chunk_index:04d}"


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(cast(dict[str, Any], raw))
    if isinstance(raw, str) and raw.strip():
        try:
            loaded: Any = json.loads(raw)
            if isinstance(loaded, dict):
                return cast(dict[str, Any], loaded)
        except json.JSONDecodeError:
            return {}
    return {}


def _kb_from_model(row: KnowledgeBaseModel, *, document_count: int) -> KnowledgeBaseRecord:
    return KnowledgeBaseRecord(
        id=row.id,
        owner_user_id=row.owner_user_id,
        name=row.name,
        domain=row.domain,
        description=row.description,
        created_at=ensure_utc(row.created_at),
        updated_at=ensure_utc(row.updated_at),
        document_count=document_count,
    )


def _doc_from_model(row: DocumentModel) -> DocumentRecord:
    return DocumentRecord(
        id=row.id,
        knowledge_base_id=row.knowledge_base_id,
        owner_user_id=row.owner_user_id,
        filename=row.filename,
        format=row.format,
        mime_type=row.mime_type,
        size_bytes=row.size_bytes,
        content_hash=row.content_hash,
        parser_track=row.parser_track,
        parser_name=row.parser_name,
        page_count=row.page_count,
        character_count=row.character_count,
        chunk_count=row.chunk_count,
        status=row.status,
        index_status=row.index_status,
        active_index_version=row.active_index_version,
        indexed_at=optional_utc(row.indexed_at),
        last_error=row.last_error,
        raw_blob_path=row.raw_blob_path,
        chunking=ChunkingConfig.from_mapping(row.chunking_json),
        metadata=dict(row.metadata_json or {}),
        created_at=ensure_utc(row.created_at),
        updated_at=ensure_utc(row.updated_at),
        deleted_at=optional_utc(row.deleted_at),
    )
