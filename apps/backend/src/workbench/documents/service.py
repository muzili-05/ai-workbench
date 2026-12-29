"""Document ingestion service and durable background job handlers for indexing and cleanup."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

from workbench.config import DocumentsSettings
from workbench.documents.blob_store import BlobStore
from workbench.documents.chunking import (
    ChunkingConfig,
    DocumentChunkDraft,
    chunk_parsed_document,
)
from workbench.documents.parser import (
    DocumentFormat,
    ParsedDocument,
    ParserTrack,
    detect_document_format,
    parse_document_bytes,
)
from workbench.documents.repository import (
    DocumentContentRecord,
    DocumentRecord,
    KnowledgeBaseRecord,
    KnowledgeRepository,
    build_chunk_id,
)
from workbench.errors import AppError
from workbench.jobs.repository import BackgroundJobRecord
from workbench.jobs.runtime import BackgroundJobRuntime, JobCancelledError, JobContext
from workbench.observability import LOGGER_NAME, emit_event, redact_text
from workbench.retrieval.embeddings import EmbeddingNotConfiguredError, EmbeddingProvider
from workbench.retrieval.vector_store import VectorChunkRecord, VectorStore, VectorStoreError
from workbench.storage.database import UnitOfWork
from workbench.storage.models import utc_now

logger = logging.getLogger(LOGGER_NAME)

JOB_TYPE_DOCUMENT_INDEX = "document.index"
JOB_TYPE_DOCUMENT_CLEANUP_VECTORS = "document.cleanup_vectors"

VALID_KNOWLEDGE_TYPES: frozenset[str] = frozenset(
    {"document", "sop", "diagnostic-case", "resume", "job-description", "reference"}
)


@dataclass(frozen=True, slots=True)
class DocumentUploadResult:
    document: DocumentRecord
    duplicate_of_document_id: str | None
    overwritten: bool
    job: BackgroundJobRecord | None


@dataclass(frozen=True, slots=True)
class ChunkPreviewItem:
    chunk_index: int
    character_count: int
    char_start: int
    char_end: int
    heading_path: str | None
    page_number: int | None
    excerpt: str


@dataclass(frozen=True, slots=True)
class ChunkPreviewResult:
    configuration: ChunkingConfig
    total_chunks: int
    truncated: bool
    items: tuple[ChunkPreviewItem, ...]


@dataclass(frozen=True, slots=True)
class DocumentDeleteResult:
    deleted: bool
    document_id: str
    vector_cleanup_queued: bool


class DocumentIngestionService:
    """Coordinates blob storage, dual-track parsing, SQL persistence, and durable indexing jobs."""

    def __init__(
        self,
        *,
        repository: KnowledgeRepository,
        uow: UnitOfWork,
        blob_store: BlobStore,
        vector_store: VectorStore,
        embedding_provider: EmbeddingProvider,
        job_runtime: BackgroundJobRuntime,
        settings: DocumentsSettings,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._repo = repository
        self._uow = uow
        self._blob_store = blob_store
        self._vector_store = vector_store
        self._embedding_provider = embedding_provider
        self._job_runtime = job_runtime
        self._settings = settings
        self._clock = clock

    def register_job_handlers(self) -> None:
        self._job_runtime.register(JOB_TYPE_DOCUMENT_INDEX, self.handle_document_index_job)
        self._job_runtime.register(
            JOB_TYPE_DOCUMENT_CLEANUP_VECTORS,
            self.handle_vector_cleanup_job,
        )

    async def list_knowledge_bases(self, *, owner_user_id: str) -> list[KnowledgeBaseRecord]:
        existing = await self._repo.list_kbs(owner_user_id=owner_user_id)
        if existing:
            return existing
        default_kb = await self._repo.ensure_default_kb(
            owner_user_id=owner_user_id,
            now=self._clock(),
        )
        return [default_kb]

    async def create_knowledge_base(
        self,
        *,
        owner_user_id: str,
        name: str,
        domain: str = "core",
        description: str = "",
    ) -> KnowledgeBaseRecord:
        cleaned_name = name.strip()
        if not cleaned_name or len(cleaned_name) > 120:
            raise AppError(
                "VALIDATION_INVALID_ARGUMENT",
                "Knowledge base name must be 1 to 120 characters.",
            )
        cleaned_domain = domain.strip().lower() or "core"
        if len(cleaned_domain) > 64:
            raise AppError("VALIDATION_INVALID_ARGUMENT", "Knowledge base domain is too long.")
        cleaned_desc = description.strip()[:500]
        return await self._repo.create_kb(
            kb_id=f"kb_{uuid4().hex}",
            owner_user_id=owner_user_id,
            name=cleaned_name,
            domain=cleaned_domain,
            description=cleaned_desc,
            now=self._clock(),
        )

    async def get_knowledge_base(
        self,
        *,
        owner_user_id: str,
        kb_id: str,
    ) -> KnowledgeBaseRecord:
        kb = await self._repo.get_kb(owner_user_id=owner_user_id, kb_id=kb_id)
        if kb is None:
            raise AppError("RESOURCE_NOT_FOUND", "Knowledge base not found.")
        return kb

    async def delete_knowledge_base(
        self,
        *,
        owner_user_id: str,
        kb_id: str,
    ) -> tuple[bool, bool]:
        existing = await self._repo.get_kb(owner_user_id=owner_user_id, kb_id=kb_id)
        if existing is None:
            raise AppError("RESOURCE_NOT_FOUND", "Knowledge base not found.")

        async with self._uow.transaction() as session:
            removed_docs = await self._repo.delete_kb(
                owner_user_id=owner_user_id,
                kb_id=kb_id,
                session=session,
            )

        for doc in removed_docs:
            with suppress(Exception):
                await self._blob_store.delete(doc.raw_blob_path)

        cleanup_queued = False
        try:
            await self._vector_store.delete_by_knowledge_base(
                owner_user_id=owner_user_id,
                knowledge_base_id=kb_id,
            )
        except VectorStoreError:
            cleanup_queued = True
            await self.enqueue_vector_cleanup(
                owner_user_id=owner_user_id,
                knowledge_base_id=kb_id,
            )
        return True, cleanup_queued

    async def ingest_document(
        self,
        *,
        owner_user_id: str,
        kb_id: str,
        filename: str,
        raw_bytes: bytes,
        mime_type: str | None = None,
        overwrite: bool = False,
        auto_index: bool = False,
        knowledge_type: str = "document",
        chunking: ChunkingConfig | None = None,
        extra_metadata: Mapping[str, Any] | None = None,
    ) -> DocumentUploadResult:
        await self.get_knowledge_base(owner_user_id=owner_user_id, kb_id=kb_id)

        cleaned_filename = Path(filename).name.strip()
        if not cleaned_filename or len(cleaned_filename) > 255:
            raise AppError("VALIDATION_INVALID_ARGUMENT", "Invalid document filename.")
        if not raw_bytes:
            raise AppError("VALIDATION_INVALID_ARGUMENT", "Uploaded file must not be empty.")
        if len(raw_bytes) > self._settings.max_upload_bytes:
            raise AppError(
                "VALIDATION_INVALID_ARGUMENT",
                "Uploaded file exceeds maximum allowed size of "
                f"{self._settings.max_upload_bytes} bytes.",
            )

        cleaned_ktype = knowledge_type.strip().lower() or "document"
        if cleaned_ktype not in VALID_KNOWLEDGE_TYPES:
            allowed = ", ".join(sorted(VALID_KNOWLEDGE_TYPES))
            raise AppError(
                "VALIDATION_INVALID_ARGUMENT",
                f"Unsupported knowledgeType '{cleaned_ktype}'. Allowed: {allowed}.",
            )

        doc_format, canonical_mime = detect_document_format(cleaned_filename, mime_type)
        effective_chunking = chunking or ChunkingConfig(
            strategy="heading-aware",
            max_characters=self._settings.default_chunk_size,
            overlap_characters=self._settings.default_chunk_overlap,
        )
        parsed = await parse_document_bytes(
            filename=cleaned_filename,
            raw_bytes=raw_bytes,
            mime_type=canonical_mime,
        )

        content_hash = f"sha256:{hashlib.sha256(raw_bytes).hexdigest()}"
        duplicate = await self._repo.find_active_by_hash(
            owner_user_id=owner_user_id,
            kb_id=kb_id,
            content_hash=content_hash,
        )
        if duplicate is not None and not overwrite:
            raise AppError(
                "BUSINESS_CONFLICT",
                "A document with identical content already exists in this knowledge base. "
                "Set overwrite=true to replace it.",
            )

        doc_id = f"doc_{uuid4().hex}"
        suffix = Path(cleaned_filename).suffix.lower() or f".{doc_format}"
        blob_path = f"{owner_user_id}/{doc_id}/raw{suffix}"
        await self._blob_store.put_bytes(blob_path, raw_bytes)

        now = self._clock()
        doc_metadata: dict[str, Any] = {
            **dict(extra_metadata or {}),
            "knowledgeType": cleaned_ktype,
            "warnings": list(parsed.warnings),
        }

        enqueued_job: BackgroundJobRecord | None = None
        overwritten_doc: DocumentRecord | None = None
        try:
            async with self._uow.transaction() as session:
                if duplicate is not None and overwrite:
                    overwritten_doc = await self._repo.soft_delete_document(
                        owner_user_id=owner_user_id,
                        doc_id=duplicate.id,
                        kb_id=kb_id,
                        now=now,
                        session=session,
                    )

                created = await self._repo.create_document_with_content(
                    doc_id=doc_id,
                    kb_id=kb_id,
                    owner_user_id=owner_user_id,
                    filename=cleaned_filename,
                    doc_format=doc_format,
                    mime_type=canonical_mime,
                    size_bytes=len(raw_bytes),
                    content_hash=content_hash,
                    parser_track=parsed.parser_track,
                    parser_name=parsed.parser_name,
                    page_count=parsed.page_count,
                    extracted_text=parsed.text,
                    sections=parsed.sections,
                    raw_blob_path=blob_path,
                    chunking=effective_chunking,
                    metadata=doc_metadata,
                    now=now,
                    session=session,
                )

                if auto_index:
                    enqueued_job = await self._job_runtime.enqueue(
                        owner_user_id=owner_user_id,
                        job_type=JOB_TYPE_DOCUMENT_INDEX,
                        resource_id=doc_id,
                        payload={
                            "documentId": doc_id,
                            "knowledgeBaseId": kb_id,
                        },
                        session=session,
                    )
        except Exception:
            with suppress(Exception):
                await self._blob_store.delete(blob_path)
            raise

        if enqueued_job is not None:
            await self._job_runtime.notify_job_subscribers(enqueued_job.id)
            self._job_runtime.notify_new_work()

        if overwritten_doc is not None:
            with suppress(Exception):
                await self._blob_store.delete(overwritten_doc.raw_blob_path)
            try:
                await self._vector_store.delete_by_document(
                    owner_user_id=owner_user_id,
                    document_id=overwritten_doc.id,
                )
            except VectorStoreError:
                await self.enqueue_vector_cleanup(
                    owner_user_id=owner_user_id,
                    document_id=overwritten_doc.id,
                )

        return DocumentUploadResult(
            document=created,
            duplicate_of_document_id=overwritten_doc.id if overwritten_doc is not None else None,
            overwritten=overwritten_doc is not None,
            job=enqueued_job,
        )

    async def list_documents(
        self,
        *,
        owner_user_id: str,
        kb_id: str,
        index_status: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[DocumentRecord], int]:
        await self.get_knowledge_base(owner_user_id=owner_user_id, kb_id=kb_id)
        return await self._repo.list_documents(
            owner_user_id=owner_user_id,
            kb_id=kb_id,
            index_status=index_status,
            limit=limit,
            offset=offset,
        )

    async def get_document(
        self,
        *,
        owner_user_id: str,
        kb_id: str,
        doc_id: str,
    ) -> DocumentRecord:
        doc = await self._repo.get_document(
            owner_user_id=owner_user_id,
            kb_id=kb_id,
            doc_id=doc_id,
        )
        if doc is None:
            raise AppError("RESOURCE_NOT_FOUND", "Document not found.")
        return doc

    async def get_document_content(
        self,
        *,
        owner_user_id: str,
        kb_id: str,
        doc_id: str,
    ) -> tuple[DocumentRecord, DocumentContentRecord]:
        doc = await self.get_document(owner_user_id=owner_user_id, kb_id=kb_id, doc_id=doc_id)
        content = await self._repo.get_document_content(
            owner_user_id=owner_user_id,
            doc_id=doc_id,
        )
        if content is None:
            raise AppError("RESOURCE_NOT_FOUND", "Document content not found.")
        return doc, content

    async def preview_chunks(
        self,
        *,
        owner_user_id: str,
        kb_id: str,
        doc_id: str,
        chunking_override: ChunkingConfig | None = None,
        limit: int = 12,
    ) -> ChunkPreviewResult:
        doc, content = await self.get_document_content(
            owner_user_id=owner_user_id,
            kb_id=kb_id,
            doc_id=doc_id,
        )
        effective_config = chunking_override or doc.chunking
        parsed = _reconstruct_parsed_document(doc, content)
        drafts = chunk_parsed_document(parsed, effective_config)
        capped = drafts[:limit]
        items = tuple(
            ChunkPreviewItem(
                chunk_index=draft.chunk_index,
                character_count=len(draft.content),
                char_start=draft.char_start,
                char_end=draft.char_end,
                heading_path=draft.heading_path_str,
                page_number=draft.page_number,
                excerpt=draft.content[:400],
            )
            for draft in capped
        )
        return ChunkPreviewResult(
            configuration=effective_config,
            total_chunks=len(drafts),
            truncated=len(drafts) > len(capped),
            items=items,
        )

    async def enqueue_index_document(
        self,
        *,
        owner_user_id: str,
        kb_id: str,
        doc_id: str,
    ) -> tuple[DocumentRecord, BackgroundJobRecord]:
        doc = await self.get_document(owner_user_id=owner_user_id, kb_id=kb_id, doc_id=doc_id)
        now = self._clock()
        async with self._uow.transaction() as session:
            updated = await self._repo.update_index_status(
                owner_user_id=owner_user_id,
                doc_id=doc.id,
                index_status="pending",
                last_error=None,
                now=now,
                session=session,
            )
            if updated is None:
                raise AppError("RESOURCE_NOT_FOUND", "Document not found.")
            job = await self._job_runtime.enqueue(
                owner_user_id=owner_user_id,
                job_type=JOB_TYPE_DOCUMENT_INDEX,
                resource_id=doc.id,
                payload={
                    "documentId": doc.id,
                    "knowledgeBaseId": kb_id,
                },
                session=session,
            )
        await self._job_runtime.notify_job_subscribers(job.id)
        self._job_runtime.notify_new_work()
        return updated, job

    async def delete_document(
        self,
        *,
        owner_user_id: str,
        kb_id: str,
        doc_id: str,
    ) -> DocumentDeleteResult:
        deleted = await self._repo.soft_delete_document(
            owner_user_id=owner_user_id,
            doc_id=doc_id,
            kb_id=kb_id,
            now=self._clock(),
        )
        if deleted is None:
            raise AppError("RESOURCE_NOT_FOUND", "Document not found.")

        with suppress(Exception):
            await self._blob_store.delete(deleted.raw_blob_path)

        cleanup_queued = False
        try:
            await self._vector_store.delete_by_document(
                owner_user_id=owner_user_id,
                document_id=deleted.id,
            )
        except VectorStoreError:
            cleanup_queued = True
            await self.enqueue_vector_cleanup(
                owner_user_id=owner_user_id,
                document_id=deleted.id,
            )
        return DocumentDeleteResult(
            deleted=True,
            document_id=deleted.id,
            vector_cleanup_queued=cleanup_queued,
        )

    async def enqueue_vector_cleanup(
        self,
        *,
        owner_user_id: str,
        document_id: str | None = None,
        knowledge_base_id: str | None = None,
        exclude_index_version: int | None = None,
        only_index_version: int | None = None,
        max_index_version: int | None = None,
    ) -> BackgroundJobRecord:
        payload: dict[str, Any] = {}
        resource_id = document_id or knowledge_base_id or "unknown"
        if document_id is not None:
            payload["documentId"] = document_id
        if knowledge_base_id is not None:
            payload["knowledgeBaseId"] = knowledge_base_id
        if exclude_index_version is not None:
            payload["excludeIndexVersion"] = int(exclude_index_version)
        if only_index_version is not None:
            payload["onlyIndexVersion"] = int(only_index_version)
        if max_index_version is not None:
            payload["maxIndexVersion"] = int(max_index_version)

        return await self._job_runtime.enqueue(
            owner_user_id=owner_user_id,
            job_type=JOB_TYPE_DOCUMENT_CLEANUP_VECTORS,
            resource_id=resource_id,
            payload=payload,
        )

    async def handle_document_index_job(self, context: JobContext) -> dict[str, Any]:
        """Durable job handler for versioned anti-zombie indexing with cooperative cancellation."""
        owner_user_id = context.job.owner_user_id
        doc_id = str(context.job.payload.get("documentId") or context.job.resource_id)

        await context.raise_if_cancelled()
        doc = await self._repo.get_document(owner_user_id=owner_user_id, doc_id=doc_id)
        if doc is None:
            with suppress(VectorStoreError):
                await self._vector_store.delete_by_document(
                    owner_user_id=owner_user_id,
                    document_id=doc_id,
                )
            return {"documentId": doc_id, "skipped": True, "reason": "document_deleted"}

        content = await self._repo.get_document_content(owner_user_id=owner_user_id, doc_id=doc_id)
        if content is None:
            raise RuntimeError(f"Document content missing for {doc_id}.")

        previous_version = doc.active_index_version
        target_version = previous_version + 1
        staged_vectors_written = False

        await self._repo.update_index_status(
            owner_user_id=owner_user_id,
            doc_id=doc.id,
            index_status="indexing",
            last_error=None,
            now=self._clock(),
        )
        await context.emit(
            "job.progress",
            {
                "stage": "chunking",
                "progress": 15,
                "documentId": doc.id,
                "targetIndexVersion": target_version,
            },
        )

        try:
            await context.raise_if_cancelled()
            parsed = _reconstruct_parsed_document(doc, content)
            drafts = chunk_parsed_document(parsed, doc.chunking)
            if not drafts:
                raise RuntimeError("Chunking produced zero indexable chunks.")

            await context.emit(
                "job.progress",
                {
                    "stage": "embedding",
                    "progress": 35,
                    "documentId": doc.id,
                    "chunkCount": len(drafts),
                },
            )

            vector_indexed = False
            if self._embedding_provider.is_configured:
                vectors = await self._embed_with_cancellation(context, drafts)
                await context.raise_if_cancelled()
                records = [
                    VectorChunkRecord(
                        chunk_id=build_chunk_id(doc.id, target_version, draft.chunk_index),
                        owner_user_id=owner_user_id,
                        knowledge_base_id=doc.knowledge_base_id,
                        document_id=doc.id,
                        index_version=target_version,
                        knowledge_type=doc.knowledge_type,
                        chunk_index=draft.chunk_index,
                        content=draft.content,
                        heading_path=draft.heading_path_str,
                        page_number=draft.page_number,
                        vector=tuple(vec),
                        metadata={
                            **draft.metadata,
                            "knowledgeType": doc.knowledge_type,
                            "indexVersion": target_version,
                            "filename": doc.filename,
                        },
                    )
                    for draft, vec in zip(drafts, vectors, strict=True)
                ]
                await context.emit(
                    "job.progress",
                    {
                        "stage": "vector_upsert",
                        "progress": 70,
                        "documentId": doc.id,
                        "chunkCount": len(records),
                    },
                )
                # Stage new version vectors BEFORE deleting previous active version.
                await self._vector_store.upsert_chunks(records)
                staged_vectors_written = True
                vector_indexed = True

            await context.raise_if_cancelled()
            await context.emit(
                "job.progress",
                {
                    "stage": "committing",
                    "progress": 88,
                    "documentId": doc.id,
                    "targetIndexVersion": target_version,
                },
            )
            committed = await self._repo.commit_indexed_chunks(
                owner_user_id=owner_user_id,
                doc_id=doc.id,
                kb_id=doc.knowledge_base_id,
                index_version=target_version,
                drafts=drafts,
                knowledge_type=doc.knowledge_type,
                now=self._clock(),
            )
            if committed is None:
                # Document was deleted mid-indexing: rollback staged vectors immediately.
                if staged_vectors_written:
                    await self._rollback_staged_vectors(
                        owner_user_id=owner_user_id,
                        document_id=doc.id,
                        staged_version=target_version,
                    )
                return {
                    "documentId": doc.id,
                    "skipped": True,
                    "reason": "document_deleted_during_indexing",
                }

            # Post-commit sweep of obsolete previous versions ONLY (indexVersion < target_version).
            # Using max_index_version prevents delayed cleanup retries from ever deleting newer
            # active versions written by subsequent re-indexing runs.
            stale_cleanup_queued = False
            if staged_vectors_written and previous_version > 0:
                obsolete_upper_bound = target_version - 1
                try:
                    await self._vector_store.delete_by_document(
                        owner_user_id=owner_user_id,
                        document_id=doc.id,
                        max_index_version=obsolete_upper_bound,
                    )
                except VectorStoreError:
                    stale_cleanup_queued = True
                    await self.enqueue_vector_cleanup(
                        owner_user_id=owner_user_id,
                        document_id=doc.id,
                        max_index_version=obsolete_upper_bound,
                    )

            return {
                "documentId": doc.id,
                "knowledgeBaseId": doc.knowledge_base_id,
                "indexVersion": target_version,
                "chunkCount": len(drafts),
                "vectorIndexed": vector_indexed,
                "lexicalIndexed": True,
                "staleCleanupQueued": stale_cleanup_queued,
            }

        except (JobCancelledError, asyncio.CancelledError):
            if staged_vectors_written:
                await self._rollback_staged_vectors(
                    owner_user_id=owner_user_id,
                    document_id=doc.id,
                    staged_version=target_version,
                )
            fallback_status = "indexed" if previous_version > 0 else "pending"
            with suppress(Exception):
                await self._repo.update_index_status(
                    owner_user_id=owner_user_id,
                    doc_id=doc.id,
                    index_status=fallback_status,
                    last_error=None,
                    now=self._clock(),
                )
            raise
        except EmbeddingNotConfiguredError as exc:
            await self._repo.update_index_status(
                owner_user_id=owner_user_id,
                doc_id=doc.id,
                index_status="failed",
                last_error=redact_text(str(exc)),
                now=self._clock(),
            )
            raise
        except Exception as exc:
            if staged_vectors_written:
                await self._rollback_staged_vectors(
                    owner_user_id=owner_user_id,
                    document_id=doc.id,
                    staged_version=target_version,
                )
            with suppress(Exception):
                await self._repo.update_index_status(
                    owner_user_id=owner_user_id,
                    doc_id=doc.id,
                    index_status="failed",
                    last_error=redact_text(str(exc)),
                    now=self._clock(),
                )
            raise

    async def handle_vector_cleanup_job(self, context: JobContext) -> dict[str, Any]:
        """Durable compensating job with active-version fencing against stale retries."""
        owner_user_id = context.job.owner_user_id
        payload = context.job.payload
        doc_id = payload.get("documentId")
        kb_id = payload.get("knowledgeBaseId")
        raw_exclude = payload.get("excludeIndexVersion")
        raw_only = payload.get("onlyIndexVersion")
        raw_max = payload.get("maxIndexVersion")
        exclude_ver = (
            int(raw_exclude)
            if isinstance(raw_exclude, int) and not isinstance(raw_exclude, bool)
            else None
        )
        only_ver = (
            int(raw_only) if isinstance(raw_only, int) and not isinstance(raw_only, bool) else None
        )
        max_ver = (
            int(raw_max) if isinstance(raw_max, int) and not isinstance(raw_max, bool) else None
        )

        if isinstance(doc_id, str) and doc_id:
            current_doc = await self._repo.get_document(
                owner_user_id=owner_user_id,
                doc_id=doc_id,
            )

            # 1. Explicit upper-bound obsolete sweep (preferred): clamp below active version.
            if max_ver is not None:
                effective_max = max_ver
                if current_doc is not None and current_doc.active_index_version > 0:
                    effective_max = min(max_ver, current_doc.active_index_version - 1)
                if effective_max < 1:
                    return {
                        "scope": "document",
                        "documentId": doc_id,
                        "skipped": True,
                        "reason": "no_obsolete_versions_below_active",
                    }
                await self._vector_store.delete_by_document(
                    owner_user_id=owner_user_id,
                    document_id=doc_id,
                    max_index_version=effective_max,
                )
                return {
                    "scope": "document",
                    "documentId": doc_id,
                    "maxIndexVersion": effective_max,
                }

            # 2. Legacy excludeIndexVersion payload: narrow to < exclude_ver to protect newer vers.
            if exclude_ver is not None:
                effective_max = exclude_ver - 1
                if current_doc is not None and current_doc.active_index_version > 0:
                    effective_max = min(effective_max, current_doc.active_index_version - 1)
                if effective_max < 1:
                    return {
                        "scope": "document",
                        "documentId": doc_id,
                        "skipped": True,
                        "reason": "stale_exclude_cleanup_superseded",
                    }
                await self._vector_store.delete_by_document(
                    owner_user_id=owner_user_id,
                    document_id=doc_id,
                    max_index_version=effective_max,
                )
                return {
                    "scope": "document",
                    "documentId": doc_id,
                    "maxIndexVersion": effective_max,
                }

            # 3. Single staged-version rollback: refuse if that version is now active.
            if only_ver is not None:
                if current_doc is not None and current_doc.active_index_version == only_ver:
                    return {
                        "scope": "document",
                        "documentId": doc_id,
                        "onlyIndexVersion": only_ver,
                        "skipped": True,
                        "reason": "target_version_is_active",
                    }
                await self._vector_store.delete_by_document(
                    owner_user_id=owner_user_id,
                    document_id=doc_id,
                    only_index_version=only_ver,
                )
                return {
                    "scope": "document",
                    "documentId": doc_id,
                    "onlyIndexVersion": only_ver,
                }

            # 4. Full document vector purge: only run when document is actually soft-deleted.
            if current_doc is not None:
                return {
                    "scope": "document",
                    "documentId": doc_id,
                    "skipped": True,
                    "reason": "document_still_active",
                }
            await self._vector_store.delete_by_document(
                owner_user_id=owner_user_id,
                document_id=doc_id,
            )
            return {
                "scope": "document",
                "documentId": doc_id,
            }

        if isinstance(kb_id, str) and kb_id:
            await self._vector_store.delete_by_knowledge_base(
                owner_user_id=owner_user_id,
                knowledge_base_id=kb_id,
            )
            return {"scope": "knowledge_base", "knowledgeBaseId": kb_id}
        return {"skipped": True, "reason": "empty_cleanup_target"}

    async def _embed_with_cancellation(
        self,
        context: JobContext,
        drafts: list[DocumentChunkDraft],
    ) -> list[list[float]]:
        vectors: list[list[float]] = []
        batch_size = 10
        for start in range(0, len(drafts), batch_size):
            await context.raise_if_cancelled()
            batch_texts = [draft.content for draft in drafts[start : start + batch_size]]
            batch_vecs = await self._embedding_provider.embed_texts(batch_texts)
            vectors.extend(batch_vecs)
        return vectors

    async def _rollback_staged_vectors(
        self,
        *,
        owner_user_id: str,
        document_id: str,
        staged_version: int,
    ) -> None:
        try:
            await self._vector_store.delete_by_document(
                owner_user_id=owner_user_id,
                document_id=document_id,
                only_index_version=staged_version,
            )
        except VectorStoreError as exc:
            emit_event(
                logger,
                "document.staged_vector_rollback_queued",
                documentId=document_id,
                stagedVersion=staged_version,
                error=redact_text(str(exc)),
            )
            with suppress(Exception):
                await self.enqueue_vector_cleanup(
                    owner_user_id=owner_user_id,
                    document_id=document_id,
                    only_index_version=staged_version,
                )


def _reconstruct_parsed_document(
    doc: DocumentRecord,
    content: DocumentContentRecord,
) -> ParsedDocument:
    warnings_raw = doc.metadata.get("warnings", [])
    warnings = (
        tuple(str(w) for w in cast(list[Any], warnings_raw))
        if isinstance(warnings_raw, list)
        else ()
    )
    return ParsedDocument(
        format=cast(DocumentFormat, doc.format),
        parser_track=cast(ParserTrack, doc.parser_track),
        parser_name=doc.parser_name,
        text=content.extracted_text,
        sections=content.sections,
        page_count=doc.page_count,
        warnings=warnings,
    )
