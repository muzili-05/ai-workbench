"""Hybrid RAG retrieval: parallel Milvus + SQLite FTS5 BM25, anti-zombie, RRF, degradable rerank."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Literal

from workbench.config import DocumentsSettings
from workbench.documents.repository import KnowledgeRepository, LexicalSearchHit
from workbench.documents.service import JOB_TYPE_DOCUMENT_CLEANUP_VECTORS
from workbench.errors import AppError
from workbench.jobs.runtime import BackgroundJobRuntime
from workbench.observability import LOGGER_NAME, emit_event, redact_text
from workbench.retrieval.embeddings import EmbeddingError, EmbeddingProvider
from workbench.retrieval.fusion import reciprocal_rank_fusion
from workbench.retrieval.rerank import RerankError, RerankProvider
from workbench.retrieval.vector_store import VectorSearchHit, VectorStore, VectorStoreError

logger = logging.getLogger(LOGGER_NAME)

RetrievalMode = Literal["hybrid", "lexical", "vector"]
VALID_RETRIEVAL_MODES: frozenset[str] = frozenset({"hybrid", "lexical", "vector"})
MAX_EXCERPT_CHARS = 480


def _empty_metadata() -> dict[str, Any]:
    return {}


@dataclass(frozen=True, slots=True)
class RetrievalHit:
    chunk_id: str
    document_id: str
    knowledge_base_id: str
    filename: str
    knowledge_type: str
    chunk_index: int
    heading_path: str | None
    page_number: int | None
    content: str
    excerpt: str
    score: float
    vector_rank: int | None
    vector_score: float | None
    lexical_rank: int | None
    lexical_score: float | None
    rrf_score: float
    rerank_rank: int | None
    rerank_score: float | None
    metadata: dict[str, Any] = field(default_factory=_empty_metadata)


@dataclass(frozen=True, slots=True)
class RetrievalCitation:
    citation_id: str
    chunk_id: str
    document_id: str
    knowledge_base_id: str
    filename: str
    knowledge_type: str
    heading_path: str | None
    page_number: int | None
    excerpt: str
    score: float


@dataclass(frozen=True, slots=True)
class RetrievalResult:
    query: str
    mode: RetrievalMode
    total_candidates: int
    vector_applied: bool
    lexical_applied: bool
    rerank_applied: bool
    degraded: bool
    rerank_skipped_reason: str | None
    warnings: tuple[str, ...]
    hits: tuple[RetrievalHit, ...]
    citations: tuple[RetrievalCitation, ...]


@dataclass
class _CandidateBucket:
    chunk_id: str
    document_id: str
    knowledge_base_id: str
    filename: str
    knowledge_type: str
    chunk_index: int
    heading_path: str | None
    page_number: int | None
    content: str
    metadata: dict[str, Any]
    vector_rank: int | None = None
    vector_score: float | None = None
    lexical_rank: int | None = None
    lexical_score: float | None = None
    rrf_score: float = 0.0
    rerank_rank: int | None = None
    rerank_score: float | None = None


class HybridRetrievalService:
    """Owner-scoped Hybrid RAG engine with filter push-down, anti-zombie check, and rerank."""

    def __init__(
        self,
        *,
        repository: KnowledgeRepository,
        vector_store: VectorStore,
        embedding_provider: EmbeddingProvider,
        rerank_provider: RerankProvider,
        job_runtime: BackgroundJobRuntime,
        settings: DocumentsSettings,
    ) -> None:
        self._repo = repository
        self._vector_store = vector_store
        self._embedding_provider = embedding_provider
        self._rerank_provider = rerank_provider
        self._job_runtime = job_runtime
        self._settings = settings

    async def search(
        self,
        *,
        owner_user_id: str,
        query: str,
        knowledge_base_ids: Sequence[str] | None = None,
        document_ids: Sequence[str] | None = None,
        knowledge_types: Sequence[str] | None = None,
        top_k: int | None = None,
        mode: RetrievalMode = "hybrid",
        use_rerank: bool = True,
    ) -> RetrievalResult:
        cleaned_query = query.strip()
        if not cleaned_query:
            raise AppError("VALIDATION_INVALID_ARGUMENT", "Search query must not be empty.")
        if mode not in VALID_RETRIEVAL_MODES:
            raise AppError(
                "VALIDATION_INVALID_ARGUMENT",
                "mode must be one of: hybrid, lexical, vector.",
            )

        effective_top_k = top_k if top_k is not None else self._settings.default_top_k
        if effective_top_k < 1 or effective_top_k > self._settings.max_top_k:
            raise AppError(
                "VALIDATION_INVALID_ARGUMENT",
                f"topK must be between 1 and {self._settings.max_top_k}.",
            )

        kb_filter = _normalize_id_filter(knowledge_base_ids)
        doc_filter = _normalize_id_filter(document_ids)
        type_filter = _normalize_id_filter(knowledge_types)

        warnings: list[str] = []
        degraded = False
        vector_applied = False
        lexical_applied = False

        run_lexical = mode in {"hybrid", "lexical"}
        run_vector = mode in {"hybrid", "vector"}

        lexical_hits: list[LexicalSearchHit] = []
        raw_vector_hits: list[VectorSearchHit] = []

        async def _do_lexical() -> list[LexicalSearchHit]:
            return await self._repo.search_lexical_bm25(
                owner_user_id=owner_user_id,
                query=cleaned_query,
                knowledge_base_ids=kb_filter,
                document_ids=doc_filter,
                knowledge_types=type_filter,
                limit=max(self._settings.lexical_candidate_limit, effective_top_k),
            )

        async def _do_vector() -> list[VectorSearchHit]:
            query_vec = await self._embedding_provider.embed_query(cleaned_query)
            return await self._vector_store.search(
                query_vector=query_vec,
                owner_user_id=owner_user_id,
                knowledge_base_ids=kb_filter,
                document_ids=doc_filter,
                knowledge_types=type_filter,
                limit=max(self._settings.vector_candidate_limit, effective_top_k),
            )

        tasks: list[Any] = []
        task_kinds: list[str] = []
        if run_lexical:
            tasks.append(_do_lexical())
            task_kinds.append("lexical")
        if run_vector:
            if not self._embedding_provider.is_configured:
                if mode == "vector":
                    raise AppError(
                        "SYSTEM_UNAVAILABLE",
                        "Embedding provider is not configured for vector retrieval.",
                    )
                warnings.append("Vector retrieval skipped: embedding provider is not configured.")
            else:
                tasks.append(_do_vector())
                task_kinds.append("vector")

        if tasks:
            outcomes = await asyncio.gather(*tasks, return_exceptions=True)
            for kind, outcome in zip(task_kinds, outcomes, strict=True):
                if kind == "lexical":
                    if isinstance(outcome, BaseException):
                        if mode == "lexical":
                            raise AppError(
                                "SYSTEM_INTERNAL_ERROR",
                                "Lexical search failed unexpectedly.",
                            ) from outcome
                        degraded = True
                        warnings.append(
                            f"Lexical search degraded: {redact_text(str(outcome))[:200]}"
                        )
                    else:
                        lexical_hits = outcome
                        lexical_applied = True
                elif kind == "vector":
                    if isinstance(outcome, BaseException):
                        if mode == "vector":
                            raise AppError(
                                "SYSTEM_UNAVAILABLE",
                                "Vector retrieval service is temporarily unavailable.",
                            ) from outcome
                        degraded = True
                        reason = (
                            redact_text(str(outcome))[:200]
                            if isinstance(outcome, (EmbeddingError, VectorStoreError))
                            else outcome.__class__.__name__
                        )
                        warnings.append(f"Vector search degraded to lexical-only: {reason}")
                        emit_event(logger, "retrieval.vector_degraded", error=reason)
                    else:
                        raw_vector_hits = outcome
                        vector_applied = True

        # Read-time anti-zombie verification: verify every vector hit against active SQL version.
        verified_vector_hits = await self._filter_zombie_vector_hits(
            owner_user_id=owner_user_id,
            raw_hits=raw_vector_hits,
        )

        # Build unified candidate map keyed by chunk_id.
        buckets: dict[str, _CandidateBucket] = {}
        vector_ranked_ids: list[str] = []
        lexical_ranked_ids: list[str] = []

        for rank, (vhit, filename, knowledge_type) in enumerate(verified_vector_hits, start=1):
            vector_ranked_ids.append(vhit.chunk_id)
            buckets[vhit.chunk_id] = _CandidateBucket(
                chunk_id=vhit.chunk_id,
                document_id=vhit.document_id,
                knowledge_base_id=vhit.knowledge_base_id,
                filename=filename,
                knowledge_type=knowledge_type,
                chunk_index=vhit.chunk_index,
                heading_path=vhit.heading_path,
                page_number=vhit.page_number,
                content=vhit.content,
                metadata=dict(vhit.metadata),
                vector_rank=rank,
                vector_score=vhit.score,
            )

        for rank, lhit in enumerate(lexical_hits, start=1):
            lexical_ranked_ids.append(lhit.chunk_id)
            existing = buckets.get(lhit.chunk_id)
            if existing is None:
                buckets[lhit.chunk_id] = _CandidateBucket(
                    chunk_id=lhit.chunk_id,
                    document_id=lhit.document_id,
                    knowledge_base_id=lhit.knowledge_base_id,
                    filename=lhit.filename,
                    knowledge_type=lhit.knowledge_type,
                    chunk_index=lhit.chunk_index,
                    heading_path=lhit.heading_path,
                    page_number=lhit.page_number,
                    content=lhit.content,
                    metadata=dict(lhit.metadata),
                    lexical_rank=rank,
                    lexical_score=lhit.bm25_score,
                )
            else:
                existing.lexical_rank = rank
                existing.lexical_score = lhit.bm25_score

        ranked_lists: list[list[str]] = []
        if vector_ranked_ids:
            ranked_lists.append(vector_ranked_ids)
        if lexical_ranked_ids:
            ranked_lists.append(lexical_ranked_ids)

        fusion_limit = max(effective_top_k, self._settings.rerank_candidate_limit)
        fused_pairs = reciprocal_rank_fusion(
            ranked_lists,
            k=self._settings.default_rrf_k,
            limit=fusion_limit,
        )
        ordered_candidates: list[_CandidateBucket] = []
        for cid, rrf_score in fused_pairs:
            bucket = buckets[cid]
            bucket.rrf_score = rrf_score
            ordered_candidates.append(bucket)

        # Optional degradable reranking over top fused candidates.
        rerank_applied = False
        rerank_skipped_reason: str | None = None
        final_candidates = ordered_candidates

        if not use_rerank:
            rerank_skipped_reason = "disabled"
        elif len(ordered_candidates) <= 1:
            rerank_skipped_reason = "insufficient_candidates"
        elif not self._rerank_provider.is_configured:
            rerank_skipped_reason = "not_configured"
        else:
            rerank_slice = ordered_candidates[: self._settings.rerank_candidate_limit]
            try:
                reranked = await self._rerank_provider.rerank(
                    query=cleaned_query,
                    documents=[c.content for c in rerank_slice],
                    top_n=min(effective_top_k, len(rerank_slice)),
                )
                if reranked:
                    reordered: list[_CandidateBucket] = []
                    used_indices: set[int] = set()
                    for r_rank, item in enumerate(reranked, start=1):
                        cand = rerank_slice[item.index]
                        cand.rerank_rank = r_rank
                        cand.rerank_score = item.score
                        reordered.append(cand)
                        used_indices.add(item.index)
                    # Append remaining RRF candidates if reranker returned fewer than top_k.
                    for idx, cand in enumerate(rerank_slice):
                        if idx not in used_indices:
                            reordered.append(cand)
                    final_candidates = reordered
                    rerank_applied = True
                else:
                    degraded = True
                    rerank_skipped_reason = "empty_rerank_response"
                    warnings.append("Rerank returned empty results; fell back to RRF ranking.")
            except (RerankError, TimeoutError, Exception) as exc:
                degraded = True
                rerank_skipped_reason = "provider_error"
                safe_err = redact_text(str(exc))[:200] or exc.__class__.__name__
                warnings.append(f"Rerank degraded to RRF ranking: {safe_err}")
                emit_event(logger, "retrieval.rerank_degraded", error=safe_err)

        selected = final_candidates[:effective_top_k]
        hits = tuple(
            RetrievalHit(
                chunk_id=cand.chunk_id,
                document_id=cand.document_id,
                knowledge_base_id=cand.knowledge_base_id,
                filename=cand.filename,
                knowledge_type=cand.knowledge_type,
                chunk_index=cand.chunk_index,
                heading_path=cand.heading_path,
                page_number=cand.page_number,
                content=cand.content,
                excerpt=_make_excerpt(cand.content),
                score=(
                    cand.rerank_score
                    if rerank_applied and cand.rerank_score is not None
                    else cand.rrf_score
                ),
                vector_rank=cand.vector_rank,
                vector_score=cand.vector_score,
                lexical_rank=cand.lexical_rank,
                lexical_score=cand.lexical_score,
                rrf_score=cand.rrf_score,
                rerank_rank=cand.rerank_rank,
                rerank_score=cand.rerank_score,
                metadata=dict(cand.metadata),
            )
            for cand in selected
        )
        citations = tuple(
            RetrievalCitation(
                citation_id=f"[{idx}]",
                chunk_id=hit.chunk_id,
                document_id=hit.document_id,
                knowledge_base_id=hit.knowledge_base_id,
                filename=hit.filename,
                knowledge_type=hit.knowledge_type,
                heading_path=hit.heading_path,
                page_number=hit.page_number,
                excerpt=hit.excerpt,
                score=hit.score,
            )
            for idx, hit in enumerate(hits, start=1)
        )

        return RetrievalResult(
            query=cleaned_query,
            mode=mode,
            total_candidates=len(buckets),
            vector_applied=vector_applied,
            lexical_applied=lexical_applied,
            rerank_applied=rerank_applied,
            degraded=degraded,
            rerank_skipped_reason=rerank_skipped_reason,
            warnings=tuple(warnings),
            hits=hits,
            citations=citations,
        )

    async def _filter_zombie_vector_hits(
        self,
        *,
        owner_user_id: str,
        raw_hits: list[VectorSearchHit],
    ) -> list[tuple[VectorSearchHit, str, str]]:
        """Drop deleted or stale-version Milvus vectors and schedule async cleanup."""
        if not raw_hits:
            return []
        doc_ids = [hit.document_id for hit in raw_hits if hit.document_id]
        active_map = await self._repo.get_active_document_versions(
            owner_user_id=owner_user_id,
            document_ids=doc_ids,
        )
        verified: list[tuple[VectorSearchHit, str, str]] = []
        zombies: dict[str, int | None] = {}

        for hit in raw_hits:
            if hit.owner_user_id != owner_user_id:
                continue
            info = active_map.get(hit.document_id)
            if info is None or info.active_index_version <= 0:
                zombies[hit.document_id] = None
                continue
            if hit.index_version != info.active_index_version:
                zombies[hit.document_id] = info.active_index_version
                continue
            verified.append((hit, info.filename, info.knowledge_type))

        for zombie_doc_id, active_ver in zombies.items():
            emit_event(
                logger,
                "retrieval.zombie_vector_filtered",
                documentId=zombie_doc_id,
                activeIndexVersion=active_ver,
            )
            payload: dict[str, Any] = {"documentId": zombie_doc_id}
            if active_ver is not None:
                payload["excludeIndexVersion"] = active_ver
            with suppress(Exception):
                await self._job_runtime.enqueue(
                    owner_user_id=owner_user_id,
                    job_type=JOB_TYPE_DOCUMENT_CLEANUP_VECTORS,
                    resource_id=zombie_doc_id,
                    payload=payload,
                )
        return verified


def _normalize_id_filter(values: Sequence[str] | None) -> list[str] | None:
    if not values:
        return None
    cleaned = [val.strip() for val in values if val and val.strip()]
    return cleaned or None


def _make_excerpt(content: str) -> str:
    collapsed = " ".join(content.split())
    if len(collapsed) <= MAX_EXCERPT_CHARS:
        return collapsed
    return collapsed[: MAX_EXCERPT_CHARS - 3].rstrip() + "..."
