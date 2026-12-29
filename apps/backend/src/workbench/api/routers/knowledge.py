"""Owner-scoped Knowledge Base, Document Ingestion, and Hybrid RAG Retrieval endpoints."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from pydantic import BaseModel, ConfigDict, Field

from workbench.api.container import AppContainer
from workbench.api.dependencies import get_container, get_current_user
from workbench.api.responses import paginated_payload, success_response
from workbench.api.routers.jobs import serialize_job
from workbench.auth.repository import UserRecord
from workbench.documents.chunking import ChunkingConfig, parse_chunking_json
from workbench.documents.repository import DocumentRecord, KnowledgeBaseRecord
from workbench.errors import AppError
from workbench.retrieval.service import RetrievalMode, RetrievalResult

router = APIRouter(tags=["knowledge"])

UPLOAD_READ_CHUNK_BYTES = 64 * 1024


class CreateKnowledgeBaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    domain: str = Field(default="core", min_length=1, max_length=64)
    description: str = Field(default="", max_length=500)


class RetrievalSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=2000)
    knowledgeBaseIds: list[str] | None = None
    documentIds: list[str] | None = None
    knowledgeTypes: list[str] | None = None
    topK: int | None = Field(default=None, ge=1, le=200)
    mode: Literal["hybrid", "lexical", "vector"] = "hybrid"
    useRerank: bool = True


@router.get("/knowledge-bases")
async def list_knowledge_bases(
    request: Request,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    items = await container.document_service.list_knowledge_bases(owner_user_id=user.id)
    return success_response(request, {"items": [_kb_payload(item) for item in items]})


@router.post("/knowledge-bases")
async def create_knowledge_base(
    request: Request,
    body: CreateKnowledgeBaseRequest,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    created = await container.document_service.create_knowledge_base(
        owner_user_id=user.id,
        name=body.name,
        domain=body.domain,
        description=body.description,
    )
    return success_response(request, _kb_payload(created), status_code=201)


@router.get("/knowledge-bases/{kb_id}")
async def get_knowledge_base(
    request: Request,
    kb_id: str,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    kb = await container.document_service.get_knowledge_base(owner_user_id=user.id, kb_id=kb_id)
    return success_response(request, _kb_payload(kb))


@router.delete("/knowledge-bases/{kb_id}")
async def delete_knowledge_base(
    request: Request,
    kb_id: str,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    deleted, cleanup_queued = await container.document_service.delete_knowledge_base(
        owner_user_id=user.id,
        kb_id=kb_id,
    )
    return success_response(
        request,
        {
            "deleted": deleted,
            "knowledgeBaseId": kb_id,
            "vectorCleanupQueued": cleanup_queued,
        },
    )


@router.get("/knowledge-bases/{kb_id}/documents")
async def list_documents(
    request: Request,
    kb_id: str,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
    index_status: Annotated[str | None, Query(alias="indexStatus", max_length=32)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> object:
    items, total = await container.document_service.list_documents(
        owner_user_id=user.id,
        kb_id=kb_id,
        index_status=index_status,
        limit=limit,
        offset=offset,
    )
    return success_response(
        request,
        paginated_payload(
            items=[_document_payload(item) for item in items],
            total=total,
            limit=limit,
            offset=offset,
        ),
    )


@router.post("/knowledge-bases/{kb_id}/documents")
async def upload_document(
    request: Request,
    kb_id: str,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
    file: Annotated[UploadFile, File(...)],
    overwrite: Annotated[bool, Form()] = False,
    auto_index: Annotated[bool, Form(alias="autoIndex")] = False,
    knowledge_type: Annotated[str, Form(alias="knowledgeType")] = "document",
    chunking: Annotated[str | None, Form()] = None,
) -> object:
    max_bytes = container.config.documents.max_upload_bytes
    raw_bytes = await _read_upload_bounded(file, max_bytes=max_bytes)
    chunking_cfg = parse_chunking_json(
        chunking,
        default_max_characters=container.config.documents.default_chunk_size,
        default_overlap_characters=container.config.documents.default_chunk_overlap,
    )
    result = await container.document_service.ingest_document(
        owner_user_id=user.id,
        kb_id=kb_id,
        filename=file.filename or "",
        raw_bytes=raw_bytes,
        mime_type=file.content_type,
        overwrite=overwrite,
        auto_index=auto_index,
        knowledge_type=knowledge_type,
        chunking=chunking_cfg,
    )
    return success_response(
        request,
        {
            "document": _document_payload(result.document),
            "duplicateOfDocumentId": result.duplicate_of_document_id,
            "overwritten": result.overwritten,
            "job": serialize_job(result.job) if result.job is not None else None,
        },
        status_code=201,
    )


@router.get("/knowledge-bases/{kb_id}/documents/{doc_id}")
async def get_document(
    request: Request,
    kb_id: str,
    doc_id: str,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    doc = await container.document_service.get_document(
        owner_user_id=user.id,
        kb_id=kb_id,
        doc_id=doc_id,
    )
    return success_response(request, _document_payload(doc))


@router.get("/knowledge-bases/{kb_id}/documents/{doc_id}/content")
async def get_document_content(
    request: Request,
    kb_id: str,
    doc_id: str,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    doc, content = await container.document_service.get_document_content(
        owner_user_id=user.id,
        kb_id=kb_id,
        doc_id=doc_id,
    )
    return success_response(
        request,
        {
            "documentId": doc.id,
            "filename": doc.filename,
            "format": doc.format,
            "parserTrack": doc.parser_track,
            "parserName": doc.parser_name,
            "pageCount": doc.page_count,
            "characterCount": doc.character_count,
            "extractedText": content.extracted_text,
            "sections": [sec.to_dict() for sec in content.sections],
            "warnings": list(doc.metadata.get("warnings", [])),
            "updatedAt": content.updated_at.isoformat(),
        },
    )


@router.get("/knowledge-bases/{kb_id}/documents/{doc_id}/chunk-preview")
async def preview_document_chunks(
    request: Request,
    kb_id: str,
    doc_id: str,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
    strategy: Annotated[str | None, Query(max_length=32)] = None,
    max_characters: Annotated[int | None, Query(alias="maxCharacters", ge=100, le=5000)] = None,
    overlap_characters: Annotated[
        int | None, Query(alias="overlapCharacters", ge=0, le=4999)
    ] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 12,
) -> object:
    override: ChunkingConfig | None = None
    if strategy is not None or max_characters is not None or overlap_characters is not None:
        doc = await container.document_service.get_document(
            owner_user_id=user.id,
            kb_id=kb_id,
            doc_id=doc_id,
        )
        raw_override: dict[str, Any] = {
            "strategy": strategy if strategy is not None else doc.chunking.strategy,
            "maxCharacters": (
                max_characters if max_characters is not None else doc.chunking.max_characters
            ),
            "overlapCharacters": (
                overlap_characters
                if overlap_characters is not None
                else doc.chunking.overlap_characters
            ),
        }
        override = ChunkingConfig.from_mapping(raw_override)

    preview = await container.document_service.preview_chunks(
        owner_user_id=user.id,
        kb_id=kb_id,
        doc_id=doc_id,
        chunking_override=override,
        limit=limit,
    )
    return success_response(
        request,
        {
            "configuration": preview.configuration.to_dict(),
            "totalChunks": preview.total_chunks,
            "truncated": preview.truncated,
            "items": [
                {
                    "chunkIndex": item.chunk_index,
                    "characterCount": item.character_count,
                    "charStart": item.char_start,
                    "charEnd": item.char_end,
                    "headingPath": item.heading_path,
                    "pageNumber": item.page_number,
                    "excerpt": item.excerpt,
                }
                for item in preview.items
            ],
        },
    )


@router.post("/knowledge-bases/{kb_id}/documents/{doc_id}:index")
async def index_document(
    request: Request,
    kb_id: str,
    doc_id: str,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    doc, job = await container.document_service.enqueue_index_document(
        owner_user_id=user.id,
        kb_id=kb_id,
        doc_id=doc_id,
    )
    return success_response(
        request,
        {
            "document": _document_payload(doc),
            "job": serialize_job(job),
        },
        status_code=202,
    )


@router.delete("/knowledge-bases/{kb_id}/documents/{doc_id}")
async def delete_document(
    request: Request,
    kb_id: str,
    doc_id: str,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    result = await container.document_service.delete_document(
        owner_user_id=user.id,
        kb_id=kb_id,
        doc_id=doc_id,
    )
    return success_response(
        request,
        {
            "deleted": result.deleted,
            "documentId": result.document_id,
            "vectorCleanupQueued": result.vector_cleanup_queued,
        },
    )


@router.post("/retrieval/search")
async def search_knowledge(
    request: Request,
    body: RetrievalSearchRequest,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    mode: RetrievalMode = body.mode
    result = await container.retrieval_service.search(
        owner_user_id=user.id,
        query=body.query,
        knowledge_base_ids=body.knowledgeBaseIds,
        document_ids=body.documentIds,
        knowledge_types=body.knowledgeTypes,
        top_k=body.topK,
        mode=mode,
        use_rerank=body.useRerank,
    )
    return success_response(request, _retrieval_payload(result))


async def _read_upload_bounded(file: UploadFile, *, max_bytes: int) -> bytes:
    """Stream-read an uploaded file with a hard byte cap to avoid unbounded memory allocation."""
    chunks: list[bytes] = []
    total = 0
    try:
        while True:
            piece = await file.read(UPLOAD_READ_CHUNK_BYTES)
            if not piece:
                break
            total += len(piece)
            if total > max_bytes:
                raise AppError(
                    "VALIDATION_INVALID_ARGUMENT",
                    f"Uploaded file exceeds maximum allowed size of {max_bytes} bytes.",
                )
            chunks.append(piece)
    finally:
        await file.close()
    return b"".join(chunks)


def _kb_payload(kb: KnowledgeBaseRecord) -> dict[str, Any]:
    return {
        "id": kb.id,
        "ownerUserId": kb.owner_user_id,
        "name": kb.name,
        "domain": kb.domain,
        "description": kb.description,
        "documentCount": kb.document_count,
        "createdAt": kb.created_at.isoformat(),
        "updatedAt": kb.updated_at.isoformat(),
    }


def _document_payload(doc: DocumentRecord) -> dict[str, Any]:
    return {
        "id": doc.id,
        "knowledgeBaseId": doc.knowledge_base_id,
        "ownerUserId": doc.owner_user_id,
        "filename": doc.filename,
        "format": doc.format,
        "mimeType": doc.mime_type,
        "sizeBytes": doc.size_bytes,
        "contentHash": doc.content_hash,
        "parserTrack": doc.parser_track,
        "parserName": doc.parser_name,
        "pageCount": doc.page_count,
        "characterCount": doc.character_count,
        "chunkCount": doc.chunk_count,
        "status": doc.status,
        "indexStatus": doc.index_status,
        "activeIndexVersion": doc.active_index_version,
        "knowledgeType": doc.knowledge_type,
        "chunking": doc.chunking.to_dict(),
        "indexedAt": doc.indexed_at.isoformat() if doc.indexed_at is not None else None,
        "lastError": doc.last_error,
        "createdAt": doc.created_at.isoformat(),
        "updatedAt": doc.updated_at.isoformat(),
    }


serialize_document = _document_payload


def _retrieval_payload(result: RetrievalResult) -> dict[str, Any]:
    return {
        "query": result.query,
        "mode": result.mode,
        "totalCandidates": result.total_candidates,
        "vectorApplied": result.vector_applied,
        "lexicalApplied": result.lexical_applied,
        "rerankApplied": result.rerank_applied,
        "degraded": result.degraded,
        "rerankSkippedReason": result.rerank_skipped_reason,
        "warnings": list(result.warnings),
        "hits": [
            {
                "chunkId": hit.chunk_id,
                "documentId": hit.document_id,
                "knowledgeBaseId": hit.knowledge_base_id,
                "filename": hit.filename,
                "knowledgeType": hit.knowledge_type,
                "chunkIndex": hit.chunk_index,
                "headingPath": hit.heading_path,
                "pageNumber": hit.page_number,
                "content": hit.content,
                "excerpt": hit.excerpt,
                "score": hit.score,
                "vectorRank": hit.vector_rank,
                "vectorScore": hit.vector_score,
                "lexicalRank": hit.lexical_rank,
                "lexicalScore": hit.lexical_score,
                "rrfScore": hit.rrf_score,
                "rerankRank": hit.rerank_rank,
                "rerankScore": hit.rerank_score,
                "metadata": hit.metadata,
            }
            for hit in result.hits
        ],
        "citations": [
            {
                "citationId": cit.citation_id,
                "chunkId": cit.chunk_id,
                "documentId": cit.document_id,
                "knowledgeBaseId": cit.knowledge_base_id,
                "filename": cit.filename,
                "knowledgeType": cit.knowledge_type,
                "headingPath": cit.heading_path,
                "pageNumber": cit.page_number,
                "excerpt": cit.excerpt,
                "score": cit.score,
            }
            for cit in result.citations
        ],
    }
