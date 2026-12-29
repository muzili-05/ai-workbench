"""Milvus vector store with centralized escaped filter push-down and anti-zombie versioning."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, cast

from workbench.config import VectorStoreSettings
from workbench.observability import redact_text


class VectorStoreError(RuntimeError):
    """Raised when a vector store operation fails."""


def _empty_metadata() -> dict[str, Any]:
    return {}


@dataclass(frozen=True, slots=True)
class VectorChunkRecord:
    chunk_id: str
    owner_user_id: str
    knowledge_base_id: str
    document_id: str
    index_version: int
    knowledge_type: str
    chunk_index: int
    content: str
    heading_path: str | None
    page_number: int | None
    vector: tuple[float, ...]
    metadata: dict[str, Any] = field(default_factory=_empty_metadata)


@dataclass(frozen=True, slots=True)
class VectorSearchHit:
    chunk_id: str
    owner_user_id: str
    knowledge_base_id: str
    document_id: str
    index_version: int
    knowledge_type: str
    chunk_index: int
    content: str
    heading_path: str | None
    page_number: int | None
    score: float
    metadata: dict[str, Any]


def escape_milvus_string(value: str) -> str:
    """Safely escape a scalar string literal for Milvus filter expressions."""
    if "\x00" in value or any(ord(ch) < 32 for ch in value):
        raise ValueError("Milvus filter value contains disallowed control characters.")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def build_milvus_search_filter(
    *,
    owner_user_id: str,
    knowledge_base_ids: Sequence[str] | None = None,
    document_ids: Sequence[str] | None = None,
    knowledge_types: Sequence[str] | None = None,
) -> str:
    """Build a strictly escaped push-down filter expression scoped to ownerUserId."""
    clauses = [f"ownerUserId == {escape_milvus_string(owner_user_id)}"]
    if knowledge_base_ids:
        escaped_kbs = ", ".join(
            escape_milvus_string(kb) for kb in dict.fromkeys(knowledge_base_ids)
        )
        clauses.append(f"knowledgeBaseId in [{escaped_kbs}]")
    if document_ids:
        escaped_docs = ", ".join(escape_milvus_string(doc) for doc in dict.fromkeys(document_ids))
        clauses.append(f"documentId in [{escaped_docs}]")
    if knowledge_types:
        escaped_types = ", ".join(
            escape_milvus_string(ktype) for ktype in dict.fromkeys(knowledge_types)
        )
        clauses.append(f"knowledgeType in [{escaped_types}]")
    return " and ".join(clauses)


def build_milvus_delete_filter(
    *,
    owner_user_id: str,
    document_id: str | None = None,
    knowledge_base_id: str | None = None,
    exclude_index_version: int | None = None,
    only_index_version: int | None = None,
    max_index_version: int | None = None,
) -> str:
    """Build a strictly escaped delete filter supporting versioned anti-zombie cleanup."""
    if document_id is None and knowledge_base_id is None:
        raise ValueError("Delete filter requires either document_id or knowledge_base_id.")
    version_filters = sum(
        1
        for flag in (exclude_index_version, only_index_version, max_index_version)
        if flag is not None
    )
    if version_filters > 1:
        raise ValueError(
            "Specify at most one of exclude_index_version, only_index_version, "
            "or max_index_version."
        )

    clauses = [f"ownerUserId == {escape_milvus_string(owner_user_id)}"]
    if knowledge_base_id is not None:
        clauses.append(f"knowledgeBaseId == {escape_milvus_string(knowledge_base_id)}")
    if document_id is not None:
        clauses.append(f"documentId == {escape_milvus_string(document_id)}")
    if exclude_index_version is not None:
        clauses.append(f"indexVersion != {int(exclude_index_version)}")
    if only_index_version is not None:
        clauses.append(f"indexVersion == {int(only_index_version)}")
    if max_index_version is not None:
        clauses.append(f"indexVersion <= {int(max_index_version)}")
    return " and ".join(clauses)


class VectorStore(Protocol):
    async def ensure_collection(self) -> None: ...

    async def health_check(self) -> tuple[bool, str]: ...

    async def upsert_chunks(self, records: Sequence[VectorChunkRecord]) -> None: ...

    async def search(
        self,
        *,
        query_vector: Sequence[float],
        owner_user_id: str,
        knowledge_base_ids: Sequence[str] | None = None,
        document_ids: Sequence[str] | None = None,
        knowledge_types: Sequence[str] | None = None,
        limit: int = 30,
    ) -> list[VectorSearchHit]: ...

    async def delete_by_document(
        self,
        *,
        owner_user_id: str,
        document_id: str,
        exclude_index_version: int | None = None,
        only_index_version: int | None = None,
        max_index_version: int | None = None,
    ) -> None: ...

    async def delete_by_knowledge_base(
        self,
        *,
        owner_user_id: str,
        knowledge_base_id: str,
    ) -> None: ...

    async def close(self) -> None: ...


class MilvusVectorStore:
    """Non-blocking PyMilvus adapter running all blocking RPC calls in asyncio.to_thread."""

    _OUTPUT_FIELDS = (
        "chunkId",
        "ownerUserId",
        "knowledgeBaseId",
        "documentId",
        "indexVersion",
        "knowledgeType",
        "chunkIndex",
        "content",
        "headingPath",
        "pageNumber",
        "metadata",
    )

    def __init__(self, settings: VectorStoreSettings) -> None:
        self._settings = settings
        self._client: Any | None = None
        self._collection_ready = False
        self._lock = asyncio.Lock()

    async def ensure_collection(self) -> None:
        if self._collection_ready and self._client is not None:
            return
        async with self._lock:
            if self._collection_ready and self._client is not None:
                return
            try:
                await asyncio.to_thread(self._ensure_collection_sync)
                self._collection_ready = True
            except Exception as exc:
                self._collection_ready = False
                raise VectorStoreError(
                    f"Milvus collection initialization failed: {redact_text(str(exc))}"
                ) from exc

    async def health_check(self) -> tuple[bool, str]:
        try:
            client = await self._get_or_create_client()
            has_col = await asyncio.to_thread(
                client.has_collection,
                self._settings.collection_name,
            )
            state = "collection_ready" if has_col else "connected_uninitialized"
            return True, f"milvus ({state})"
        except Exception:
            return False, "milvus unreachable"

    async def upsert_chunks(self, records: Sequence[VectorChunkRecord]) -> None:
        if not records:
            return
        await self.ensure_collection()
        rows = [_record_to_milvus_row(rec) for rec in records]
        client = await self._get_or_create_client()
        batch_size = 200
        try:
            for start in range(0, len(rows), batch_size):
                batch = rows[start : start + batch_size]
                await asyncio.to_thread(
                    client.upsert,
                    collection_name=self._settings.collection_name,
                    data=batch,
                )
        except Exception as exc:
            raise VectorStoreError(
                f"Milvus upsert failed: {redact_text(str(exc))}"
            ) from exc

    async def search(
        self,
        *,
        query_vector: Sequence[float],
        owner_user_id: str,
        knowledge_base_ids: Sequence[str] | None = None,
        document_ids: Sequence[str] | None = None,
        knowledge_types: Sequence[str] | None = None,
        limit: int = 30,
    ) -> list[VectorSearchHit]:
        await self.ensure_collection()
        filter_expr = build_milvus_search_filter(
            owner_user_id=owner_user_id,
            knowledge_base_ids=knowledge_base_ids,
            document_ids=document_ids,
            knowledge_types=knowledge_types,
        )
        client = await self._get_or_create_client()
        search_params: dict[str, Any] = {
            "metric_type": self._settings.metric_type,
            "params": dict(self._settings.search_params),
        }
        try:
            raw_results: Any = await asyncio.to_thread(
                client.search,
                collection_name=self._settings.collection_name,
                data=[list(query_vector)],
                filter=filter_expr,
                limit=limit,
                output_fields=list(self._OUTPUT_FIELDS),
                search_params=search_params,
            )
        except Exception as exc:
            raise VectorStoreError(
                f"Milvus search failed: {redact_text(str(exc))}"
            ) from exc

        hits: list[VectorSearchHit] = []
        if not raw_results:
            return hits
        first_query_hits = raw_results[0]
        for item in first_query_hits:
            entity = cast(dict[str, Any], item.get("entity", item))
            distance = float(item.get("distance", item.get("score", 0.0)))
            raw_page = entity.get("pageNumber")
            page_number = int(raw_page) if isinstance(raw_page, int) and raw_page > 0 else None
            heading = str(entity.get("headingPath") or "").strip() or None
            meta = entity.get("metadata")
            hits.append(
                VectorSearchHit(
                    chunk_id=str(entity.get("chunkId", item.get("id", ""))),
                    owner_user_id=str(entity.get("ownerUserId", owner_user_id)),
                    knowledge_base_id=str(entity.get("knowledgeBaseId", "")),
                    document_id=str(entity.get("documentId", "")),
                    index_version=int(entity.get("indexVersion", 0)),
                    knowledge_type=str(entity.get("knowledgeType", "document")),
                    chunk_index=int(entity.get("chunkIndex", 0)),
                    content=str(entity.get("content", "")),
                    heading_path=heading,
                    page_number=page_number,
                    score=distance,
                    metadata=dict(cast(dict[str, Any], meta)) if isinstance(meta, dict) else {},
                )
            )
        return hits

    async def delete_by_document(
        self,
        *,
        owner_user_id: str,
        document_id: str,
        exclude_index_version: int | None = None,
        only_index_version: int | None = None,
        max_index_version: int | None = None,
    ) -> None:
        filter_expr = build_milvus_delete_filter(
            owner_user_id=owner_user_id,
            document_id=document_id,
            exclude_index_version=exclude_index_version,
            only_index_version=only_index_version,
            max_index_version=max_index_version,
        )
        await self._delete_by_filter(filter_expr)

    async def delete_by_knowledge_base(
        self,
        *,
        owner_user_id: str,
        knowledge_base_id: str,
    ) -> None:
        filter_expr = build_milvus_delete_filter(
            owner_user_id=owner_user_id,
            knowledge_base_id=knowledge_base_id,
        )
        await self._delete_by_filter(filter_expr)

    async def close(self) -> None:
        async with self._lock:
            client = self._client
            self._client = None
            self._collection_ready = False
        if client is not None:
            close_fn = getattr(client, "close", None)
            if callable(close_fn):
                await asyncio.to_thread(close_fn)

    async def _delete_by_filter(self, filter_expr: str) -> None:
        try:
            client = await self._get_or_create_client()
            has_col = await asyncio.to_thread(
                client.has_collection,
                self._settings.collection_name,
            )
            if not has_col:
                return
            await asyncio.to_thread(
                client.delete,
                collection_name=self._settings.collection_name,
                filter=filter_expr,
            )
        except Exception as exc:
            raise VectorStoreError(
                f"Milvus delete failed: {redact_text(str(exc))}"
            ) from exc

    async def _get_or_create_client(self) -> Any:
        if self._client is not None:
            return self._client
        async with self._lock:
            if self._client is None:
                self._client = await asyncio.to_thread(self._create_client_sync)
            return self._client

    def _create_client_sync(self) -> Any:
        from pymilvus import MilvusClient  # type: ignore[import-untyped]

        return MilvusClient(
            uri=self._settings.uri,
            timeout=self._settings.timeout_seconds,
        )

    def _ensure_collection_sync(self) -> None:
        from pymilvus import DataType  # type: ignore[import-untyped]

        if self._client is None:
            self._client = self._create_client_sync()
        client: Any = self._client
        col = self._settings.collection_name
        if not client.has_collection(col):
            schema = client.create_schema(auto_id=False, enable_dynamic_field=False)
            schema.add_field("chunkId", DataType.VARCHAR, is_primary=True, max_length=128)
            schema.add_field("ownerUserId", DataType.VARCHAR, max_length=64)
            schema.add_field("knowledgeBaseId", DataType.VARCHAR, max_length=64)
            schema.add_field("documentId", DataType.VARCHAR, max_length=64)
            schema.add_field("indexVersion", DataType.INT64)
            schema.add_field("knowledgeType", DataType.VARCHAR, max_length=64)
            schema.add_field("chunkIndex", DataType.INT64)
            schema.add_field("content", DataType.VARCHAR, max_length=65535)
            schema.add_field("headingPath", DataType.VARCHAR, max_length=512)
            schema.add_field("pageNumber", DataType.INT64)
            schema.add_field("metadata", DataType.JSON)
            schema.add_field(
                "vector",
                DataType.FLOAT_VECTOR,
                dim=self._settings.vector_dimension,
            )

            index_params = client.prepare_index_params()
            for scalar_field in (
                "ownerUserId",
                "knowledgeBaseId",
                "documentId",
                "indexVersion",
                "knowledgeType",
            ):
                index_params.add_index(field_name=scalar_field, index_type="AUTOINDEX")
            index_params.add_index(
                field_name="vector",
                index_type=self._settings.index_type,
                metric_type=self._settings.metric_type,
                params=dict(self._settings.index_params),
            )
            client.create_collection(
                collection_name=col,
                schema=schema,
                index_params=index_params,
            )
        client.load_collection(col)


def _record_to_milvus_row(record: VectorChunkRecord) -> dict[str, Any]:
    return {
        "chunkId": record.chunk_id[:128],
        "ownerUserId": record.owner_user_id[:64],
        "knowledgeBaseId": record.knowledge_base_id[:64],
        "documentId": record.document_id[:64],
        "indexVersion": int(record.index_version),
        "knowledgeType": record.knowledge_type[:64],
        "chunkIndex": int(record.chunk_index),
        "content": record.content[:65000],
        "headingPath": (record.heading_path or "")[:512],
        "pageNumber": int(record.page_number) if record.page_number is not None else -1,
        "metadata": dict(record.metadata),
        "vector": list(record.vector),
    }


class InMemoryVectorStore:
    """Deterministic cosine-similarity VectorStore for unit/integration tests and offline dev."""

    def __init__(self, *, fail_operations: bool = False) -> None:
        self._records: dict[str, VectorChunkRecord] = {}
        self.fail_operations = fail_operations
        self.fail_deletes = False
        self.last_search_filter: str | None = None
        self.last_delete_filter: str | None = None

    @property
    def records(self) -> dict[str, VectorChunkRecord]:
        return self._records

    async def ensure_collection(self) -> None:
        if self.fail_operations:
            raise VectorStoreError("Simulated vector store outage.")

    async def health_check(self) -> tuple[bool, str]:
        if self.fail_operations:
            return False, "in-memory vector store simulated outage"
        return True, f"in-memory ({len(self._records)} chunks)"

    async def upsert_chunks(self, records: Sequence[VectorChunkRecord]) -> None:
        if self.fail_operations:
            raise VectorStoreError("Simulated vector store outage on upsert.")
        for rec in records:
            self._records[rec.chunk_id] = rec

    async def search(
        self,
        *,
        query_vector: Sequence[float],
        owner_user_id: str,
        knowledge_base_ids: Sequence[str] | None = None,
        document_ids: Sequence[str] | None = None,
        knowledge_types: Sequence[str] | None = None,
        limit: int = 30,
    ) -> list[VectorSearchHit]:
        if self.fail_operations:
            raise VectorStoreError("Simulated vector store outage on search.")
        self.last_search_filter = build_milvus_search_filter(
            owner_user_id=owner_user_id,
            knowledge_base_ids=knowledge_base_ids,
            document_ids=document_ids,
            knowledge_types=knowledge_types,
        )
        kb_set = set(knowledge_base_ids) if knowledge_base_ids else None
        doc_set = set(document_ids) if document_ids else None
        type_set = set(knowledge_types) if knowledge_types else None

        scored: list[tuple[float, VectorChunkRecord]] = []
        for rec in self._records.values():
            if rec.owner_user_id != owner_user_id:
                continue
            if kb_set is not None and rec.knowledge_base_id not in kb_set:
                continue
            if doc_set is not None and rec.document_id not in doc_set:
                continue
            if type_set is not None and rec.knowledge_type not in type_set:
                continue
            score = _cosine_similarity(query_vector, rec.vector)
            scored.append((score, rec))

        scored.sort(key=lambda pair: (-pair[0], pair[1].chunk_id))
        return [
            VectorSearchHit(
                chunk_id=rec.chunk_id,
                owner_user_id=rec.owner_user_id,
                knowledge_base_id=rec.knowledge_base_id,
                document_id=rec.document_id,
                index_version=rec.index_version,
                knowledge_type=rec.knowledge_type,
                chunk_index=rec.chunk_index,
                content=rec.content,
                heading_path=rec.heading_path,
                page_number=rec.page_number,
                score=score,
                metadata=dict(rec.metadata),
            )
            for score, rec in scored[:limit]
        ]

    async def delete_by_document(
        self,
        *,
        owner_user_id: str,
        document_id: str,
        exclude_index_version: int | None = None,
        only_index_version: int | None = None,
        max_index_version: int | None = None,
    ) -> None:
        if self.fail_operations or self.fail_deletes:
            raise VectorStoreError("Simulated vector store outage on delete.")
        self.last_delete_filter = build_milvus_delete_filter(
            owner_user_id=owner_user_id,
            document_id=document_id,
            exclude_index_version=exclude_index_version,
            only_index_version=only_index_version,
            max_index_version=max_index_version,
        )
        to_remove: list[str] = []
        for chunk_id, rec in self._records.items():
            if rec.owner_user_id != owner_user_id or rec.document_id != document_id:
                continue
            if exclude_index_version is not None and rec.index_version == exclude_index_version:
                continue
            if only_index_version is not None and rec.index_version != only_index_version:
                continue
            if max_index_version is not None and rec.index_version > max_index_version:
                continue
            to_remove.append(chunk_id)
        for chunk_id in to_remove:
            self._records.pop(chunk_id, None)

    async def delete_by_knowledge_base(
        self,
        *,
        owner_user_id: str,
        knowledge_base_id: str,
    ) -> None:
        if self.fail_operations or self.fail_deletes:
            raise VectorStoreError("Simulated vector store outage on KB delete.")
        self.last_delete_filter = build_milvus_delete_filter(
            owner_user_id=owner_user_id,
            knowledge_base_id=knowledge_base_id,
        )
        to_remove = [
            cid
            for cid, rec in self._records.items()
            if rec.owner_user_id == owner_user_id and rec.knowledge_base_id == knowledge_base_id
        ]
        for cid in to_remove:
            self._records.pop(cid, None)

    async def close(self) -> None:
        return None


def _cosine_similarity(left: Sequence[float], right: Sequence[float]) -> float:
    if len(left) != len(right) or not left:
        return 0.0
    dot = sum(a * b for a, b in zip(left, right, strict=True))
    norm_l = math.sqrt(sum(a * a for a in left))
    norm_r = math.sqrt(sum(b * b for b in right))
    if norm_l == 0.0 or norm_r == 0.0:
        return 0.0
    return dot / (norm_l * norm_r)
