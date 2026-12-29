"""Stage 2 integration tests: ingestion, separated storage, Hybrid RAG, rerank, anti-zombie."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from httpx import AsyncClient

from tests.conftest import DeterministicEmbeddingProvider, MutableClock, StubRerankProvider
from workbench.api.container import AppContainer
from workbench.config import LlmSettings
from workbench.documents.service import JOB_TYPE_DOCUMENT_CLEANUP_VECTORS
from workbench.retrieval.embeddings import EmbeddingError, OpenAICompatibleEmbeddingClient
from workbench.retrieval.fusion import reciprocal_rank_fusion
from workbench.retrieval.rerank import HttpRerankClient, RerankError
from workbench.retrieval.vector_store import (
    InMemoryVectorStore,
    VectorChunkRecord,
    build_milvus_delete_filter,
    build_milvus_search_filter,
)


async def _register_and_headers(
    client: AsyncClient,
    *,
    email: str,
    password: str = "StrongPass123!",
) -> dict[str, str]:
    resp = await client.post(
        "/auth/register",
        json={"email": email, "password": password, "displayName": email.split("@")[0]},
    )
    assert resp.status_code == 201, resp.text
    token = resp.json()["data"]["accessToken"]
    return {"Authorization": f"Bearer {token}"}


async def _wait_for_job_terminal(
    client: AsyncClient,
    *,
    headers: dict[str, str],
    job_id: str,
    timeout_seconds: float = 5.0,
) -> dict[str, Any]:
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    while asyncio.get_running_loop().time() < deadline:
        resp = await client.get(f"/jobs/{job_id}", headers=headers)
        assert resp.status_code == 200
        job = resp.json()["data"]
        if job["status"] in {"succeeded", "failed", "cancelled"}:
            return job
        await asyncio.sleep(0.05)
    raise AssertionError(f"Job {job_id} did not reach terminal state within {timeout_seconds}s")


def test_milvus_filter_pushdown_escaping_and_rrf() -> None:
    search_filter = build_milvus_search_filter(
        owner_user_id='usr_"1"\\a',
        knowledge_base_ids=["kb_1", "kb_2"],
        document_ids=["doc_a"],
        knowledge_types=["sop"],
    )
    assert 'ownerUserId == "usr_\\"1\\"\\\\a"' in search_filter
    assert 'knowledgeBaseId in ["kb_1", "kb_2"]' in search_filter
    assert 'documentId in ["doc_a"]' in search_filter
    assert 'knowledgeType in ["sop"]' in search_filter

    delete_filter = build_milvus_delete_filter(
        owner_user_id="usr_1",
        document_id="doc_a",
        exclude_index_version=3,
    )
    assert delete_filter == 'ownerUserId == "usr_1" and documentId == "doc_a" and indexVersion != 3'

    with pytest.raises(ValueError):
        build_milvus_search_filter(owner_user_id="usr\x00bad")

    fused = reciprocal_rank_fusion([["c1", "c2", "c3"], ["c2", "c4", "c1"]], k=60)
    assert fused[0][0] == "c1" or fused[0][0] == "c2"
    # Both c1 (rank 1 + rank 3) and c2 (rank 2 + rank 1) outrank single-branch c3/c4.
    top_two = {fused[0][0], fused[1][0]}
    assert top_two == {"c1", "c2"}


async def test_document_lifecycle_separated_content_and_owner_isolation(
    client: AsyncClient,
    vector_store: InMemoryVectorStore,
) -> None:
    alice = await _register_and_headers(client, email="alice@example.com")
    bob = await _register_and_headers(client, email="bob@example.com")

    # Auto-provisions default KB on first list.
    kb_list = await client.get("/knowledge-bases", headers=alice)
    assert kb_list.status_code == 200
    kbs = kb_list.json()["data"]["items"]
    assert len(kbs) == 1
    kb_id = kbs[0]["id"]

    # Cross-user KB access returns 404.
    bob_kb_get = await client.get(f"/knowledge-bases/{kb_id}", headers=bob)
    assert bob_kb_get.status_code == 404

    markdown_body = (
        "# Redis Timeout Runbook\n\n"
        "当出现数据库连接超时或 Redis 延迟飙升时，先检查连接池与慢查询日志。\n\n"
        "## Immediate Mitigation\n\n"
        "Execute `redis-cli slowlog get 20` and inspect ERR_POOL_EXHAUSTED metrics.\n"
    ).encode()

    # Upload document (no autoIndex yet).
    upload_resp = await client.post(
        f"/knowledge-bases/{kb_id}/documents",
        headers=alice,
        files={"file": ("redis_runbook.md", markdown_body, "text/markdown")},
        data={
            "knowledgeType": "sop",
            "chunking": json.dumps(
                {"strategy": "heading-aware", "maxCharacters": 400, "overlapCharacters": 50}
            ),
        },
    )
    assert upload_resp.status_code == 201, upload_resp.text
    upload_data = upload_resp.json()["data"]
    doc = upload_data["document"]
    doc_id = doc["id"]
    assert doc["indexStatus"] == "pending"
    assert doc["activeIndexVersion"] == 0
    assert doc["knowledgeType"] == "sop"
    assert "extractedText" not in doc

    # List documents returns lightweight metadata ONLY (never returns extractedText).
    list_resp = await client.get(f"/knowledge-bases/{kb_id}/documents", headers=alice)
    assert list_resp.status_code == 200
    list_items = list_resp.json()["data"]["items"]
    assert len(list_items) == 1
    assert "extractedText" not in list_items[0]

    # Separated content endpoint returns full extracted text & structural sections.
    content_resp = await client.get(
        f"/knowledge-bases/{kb_id}/documents/{doc_id}/content",
        headers=alice,
    )
    assert content_resp.status_code == 200
    content_data = content_resp.json()["data"]
    assert "ERR_POOL_EXHAUSTED" in content_data["extractedText"]
    assert len(content_data["sections"]) >= 2

    # Duplicate upload rejected with 409 unless overwrite=true.
    dup_resp = await client.post(
        f"/knowledge-bases/{kb_id}/documents",
        headers=alice,
        files={"file": ("redis_runbook.md", markdown_body, "text/markdown")},
    )
    assert dup_resp.status_code == 409
    assert dup_resp.json()["error"]["code"] == "BUSINESS_CONFLICT"

    # Chunk preview matches exact indexing chunk count.
    preview_resp = await client.get(
        f"/knowledge-bases/{kb_id}/documents/{doc_id}/chunk-preview",
        headers=alice,
    )
    assert preview_resp.status_code == 200
    preview_total = preview_resp.json()["data"]["totalChunks"]
    assert preview_total >= 2

    # Trigger durable indexing job.
    idx_resp = await client.post(
        f"/knowledge-bases/{kb_id}/documents/{doc_id}:index",
        headers=alice,
    )
    assert idx_resp.status_code == 202
    job_id = idx_resp.json()["data"]["job"]["id"]
    final_job = await _wait_for_job_terminal(client, headers=alice, job_id=job_id)
    assert final_job["status"] == "succeeded"

    doc_after = (
        await client.get(f"/knowledge-bases/{kb_id}/documents/{doc_id}", headers=alice)
    ).json()["data"]
    assert doc_after["indexStatus"] == "indexed"
    assert doc_after["activeIndexVersion"] == 1
    assert doc_after["chunkCount"] == preview_total
    assert len(vector_store.records) == preview_total

    # Bob cannot access Alice's document or find it in retrieval.
    assert (
        await client.get(f"/knowledge-bases/{kb_id}/documents/{doc_id}", headers=bob)
    ).status_code == 404
    bob_search = await client.post(
        "/retrieval/search",
        headers=bob,
        json={"query": "ERR_POOL_EXHAUSTED 数据库连接超时"},
    )
    assert bob_search.status_code == 200
    assert bob_search.json()["data"]["hits"] == []

    # Overwrite duplicate with overwrite=true replaces old doc and sweeps old vectors.
    overwrite_resp = await client.post(
        f"/knowledge-bases/{kb_id}/documents",
        headers=alice,
        files={"file": ("redis_runbook.md", markdown_body, "text/markdown")},
        data={"overwrite": "true"},
    )
    assert overwrite_resp.status_code == 201
    ow_data = overwrite_resp.json()["data"]
    assert ow_data["overwritten"] is True
    assert ow_data["duplicateOfDocumentId"] == doc_id
    assert ow_data["document"]["id"] != doc_id
    assert len(vector_store.records) == 0


async def test_hybrid_search_pushdown_fts5_bm25_and_degradable_rerank(
    client: AsyncClient,
    vector_store: InMemoryVectorStore,
    rerank_provider: StubRerankProvider,
) -> None:
    headers = await _register_and_headers(client, email="rag@example.com")
    kb_id = (await client.get("/knowledge-bases", headers=headers)).json()["data"]["items"][0]["id"]

    doc_a_bytes = (
        "# Kubernetes OOMKilled Guide\n\n"
        "当容器触发 OOMKilled 退出码 137 时，需要检查 JVM 堆内存与容器 cgroup 限制。\n"
    ).encode()
    doc_b_bytes = (
        b"# Resume Backend Project\n\n"
        b"Designed an asynchronous FastAPI retrieval pipeline with Milvus HNSW and SQLite FTS5. "
        b"SPECIAL_RERANK_TARGET_TOKEN.\n"
    )

    up_a = await client.post(
        f"/knowledge-bases/{kb_id}/documents",
        headers=headers,
        files={"file": ("k8s_oom.md", doc_a_bytes, "text/markdown")},
        data={"autoIndex": "true", "knowledgeType": "sop"},
    )
    up_b = await client.post(
        f"/knowledge-bases/{kb_id}/documents",
        headers=headers,
        files={"file": ("resume_proj.md", doc_b_bytes, "text/markdown")},
        data={"autoIndex": "true", "knowledgeType": "resume"},
    )
    assert up_a.status_code == 201 and up_b.status_code == 201
    doc_a_id = up_a.json()["data"]["document"]["id"]
    doc_b_id = up_b.json()["data"]["document"]["id"]
    await _wait_for_job_terminal(client, headers=headers, job_id=up_a.json()["data"]["job"]["id"])
    await _wait_for_job_terminal(client, headers=headers, job_id=up_b.json()["data"]["job"]["id"])

    # 1. Bilingual SQLite FTS5 BM25 lexical search (Chinese + technical code).
    lex_resp = await client.post(
        "/retrieval/search",
        headers=headers,
        json={"query": "容器触发 OOMKilled 堆内存", "mode": "lexical", "topK": 5},
    )
    assert lex_resp.status_code == 200
    lex_data = lex_resp.json()["data"]
    assert lex_data["lexicalApplied"] is True
    assert lex_data["vectorApplied"] is False
    assert len(lex_data["hits"]) == 1
    assert lex_data["hits"][0]["documentId"] == doc_a_id
    assert lex_data["hits"][0]["lexicalScore"] > 0

    # 2. Hybrid search with push-down documentIds & knowledgeTypes filters.
    scoped_resp = await client.post(
        "/retrieval/search",
        headers=headers,
        json={
            "query": "FastAPI Milvus OOMKilled",
            "documentIds": [doc_b_id],
            "knowledgeTypes": ["resume"],
            "mode": "hybrid",
            "topK": 5,
        },
    )
    assert scoped_resp.status_code == 200
    scoped_data = scoped_resp.json()["data"]
    assert scoped_data["vectorApplied"] is True
    assert scoped_data["lexicalApplied"] is True
    assert scoped_data["rerankApplied"] is False
    assert scoped_data["degraded"] is False
    assert len(scoped_data["hits"]) == 1
    assert scoped_data["hits"][0]["documentId"] == doc_b_id
    # Confirm push-down filter expression included ownerUserId, documentId, and knowledgeType.
    assert vector_store.last_search_filter is not None
    assert f'documentId in ["{doc_b_id}"]' in vector_store.last_search_filter
    assert 'knowledgeType in ["resume"]' in vector_store.last_search_filter

    # 3. Enable reranker -> reranker promotes doc_b to rank 1 cleanly.
    rerank_provider.configured = True
    rerank_provider.boost_keyword = "SPECIAL_RERANK_TARGET_TOKEN"
    reranked_resp = await client.post(
        "/retrieval/search",
        headers=headers,
        json={"query": "OOMKilled FastAPI", "mode": "hybrid", "topK": 5, "useRerank": True},
    )
    assert reranked_resp.status_code == 200
    reranked_data = reranked_resp.json()["data"]
    assert reranked_data["rerankApplied"] is True
    assert reranked_data["degraded"] is False
    assert reranked_data["hits"][0]["documentId"] == doc_b_id
    assert reranked_data["hits"][0]["rerankRank"] == 1

    # 4. Reranker fails at runtime -> gracefully degrades to RRF without failing search!
    rerank_provider.fail_with_error = True
    degraded_resp = await client.post(
        "/retrieval/search",
        headers=headers,
        json={"query": "OOMKilled FastAPI", "mode": "hybrid", "topK": 5, "useRerank": True},
    )
    assert degraded_resp.status_code == 200
    degraded_data = degraded_resp.json()["data"]
    assert degraded_data["rerankApplied"] is False
    assert degraded_data["degraded"] is True
    assert degraded_data["rerankSkippedReason"] == "provider_error"
    assert len(degraded_data["warnings"]) >= 1
    assert len(degraded_data["hits"]) >= 1
    assert len(degraded_data["citations"]) == len(degraded_data["hits"])

    # 5. Vector store outage during hybrid search -> degrades cleanly to SQLite FTS5 lexical-only!
    rerank_provider.configured = False
    vector_store.fail_operations = True
    vec_degraded_resp = await client.post(
        "/retrieval/search",
        headers=headers,
        json={"query": "OOMKilled 堆内存", "mode": "hybrid", "topK": 5},
    )
    assert vec_degraded_resp.status_code == 200
    vec_degraded = vec_degraded_resp.json()["data"]
    assert vec_degraded["vectorApplied"] is False
    assert vec_degraded["lexicalApplied"] is True
    assert vec_degraded["degraded"] is True
    assert vec_degraded["hits"][0]["documentId"] == doc_a_id
    vector_store.fail_operations = False


async def test_anti_zombie_versioned_reindex_and_deferred_delete_cleanup(
    client: AsyncClient,
    container: AppContainer,
    clock: MutableClock,
    vector_store: InMemoryVectorStore,
    embedding_provider: DeterministicEmbeddingProvider,
) -> None:
    headers = await _register_and_headers(client, email="zombie@example.com")
    kb_id = (await client.get("/knowledge-bases", headers=headers)).json()["data"]["items"][0]["id"]
    me_id = (await client.get("/auth/me", headers=headers)).json()["data"]["user"]["id"]

    upload = await client.post(
        f"/knowledge-bases/{kb_id}/documents",
        headers=headers,
        files={
            "file": (
                "service_notes.md",
                b"# Payment Gateway\n\nPrimary payment settlement pipeline runs on Kafka.\n",
                "text/markdown",
            )
        },
        data={"autoIndex": "true"},
    )
    assert upload.status_code == 201
    doc_id = upload.json()["data"]["document"]["id"]
    await _wait_for_job_terminal(client, headers=headers, job_id=upload.json()["data"]["job"]["id"])

    # Re-index to version 2 -> version 1 vectors MUST be cleaned up, only version 2 remains.
    reindex = await client.post(
        f"/knowledge-bases/{kb_id}/documents/{doc_id}:index",
        headers=headers,
    )
    assert reindex.status_code == 202
    await _wait_for_job_terminal(
        client,
        headers=headers,
        job_id=reindex.json()["data"]["job"]["id"],
    )
    versions_in_store = {rec.index_version for rec in vector_store.records.values()}
    assert versions_in_store == {2}

    # Inject a simulated zombie v1 vector AND a deleted-doc vector directly into Milvus store!
    sample_vec = tuple(await embedding_provider.embed_query("Kafka payment settlement"))
    vector_store.records["zombie_v1"] = VectorChunkRecord(
        chunk_id="zombie_v1",
        owner_user_id=me_id,
        knowledge_base_id=kb_id,
        document_id=doc_id,
        index_version=1,
        knowledge_type="document",
        chunk_index=0,
        content="STALE_V1_ZOMBIE_CONTENT Kafka payment settlement",
        heading_path="Stale",
        page_number=None,
        vector=sample_vec,
    )
    vector_store.records["zombie_deleted"] = VectorChunkRecord(
        chunk_id="zombie_deleted",
        owner_user_id=me_id,
        knowledge_base_id=kb_id,
        document_id="doc_already_deleted",
        index_version=1,
        knowledge_type="document",
        chunk_index=0,
        content="DELETED_DOC_ZOMBIE_CONTENT Kafka payment settlement",
        heading_path="Deleted",
        page_number=None,
        vector=sample_vec,
    )

    # Read-time anti-zombie verification MUST drop both zombies and return ONLY active v2!
    search_resp = await client.post(
        "/retrieval/search",
        headers=headers,
        json={"query": "Kafka payment settlement", "mode": "vector", "topK": 10},
    )
    assert search_resp.status_code == 200
    hits = search_resp.json()["data"]["hits"]
    assert len(hits) == 1
    assert hits[0]["chunkId"] not in {"zombie_v1", "zombie_deleted"}
    assert "ZOMBIE" not in hits[0]["content"]

    # Wait briefly for async zombie cleanup jobs enqueued by read-time verification.
    deadline = asyncio.get_running_loop().time() + 3.0
    while asyncio.get_running_loop().time() < deadline:
        if "zombie_v1" not in vector_store.records and "zombie_deleted" not in vector_store.records:
            break
        await asyncio.sleep(0.05)
    assert "zombie_v1" not in vector_store.records
    assert "zombie_deleted" not in vector_store.records

    # Simulate Milvus delete outage during DELETE /documents/{doc_id}:
    # DELETE still succeeds, queues durable cleanup job, and search immediately sees 0 hits!
    vector_store.fail_deletes = True
    del_resp = await client.delete(f"/knowledge-bases/{kb_id}/documents/{doc_id}", headers=headers)
    assert del_resp.status_code == 200
    del_data = del_resp.json()["data"]
    assert del_data["deleted"] is True
    assert del_data["vectorCleanupQueued"] is True

    # Immediately after delete (even while Milvus still has vectors), hybrid search returns 0 hits!
    post_del_search = await client.post(
        "/retrieval/search",
        headers=headers,
        json={"query": "Kafka payment settlement", "mode": "hybrid", "topK": 5},
    )
    assert post_del_search.status_code == 200
    assert post_del_search.json()["data"]["hits"] == []

    # Restore Milvus deletes and advance test clock past retry backoff so durable cleanup runs!
    vector_store.fail_deletes = False
    jobs_resp = await client.get(
        f"/jobs?jobType={JOB_TYPE_DOCUMENT_CLEANUP_VECTORS}",
        headers=headers,
    )
    assert jobs_resp.status_code == 200
    cleanup_jobs = jobs_resp.json()["data"]["items"]
    assert len(cleanup_jobs) >= 1
    clock.advance(seconds=10)
    container.job_runtime.notify_new_work()
    deadline = asyncio.get_running_loop().time() + 5.0
    while asyncio.get_running_loop().time() < deadline:
        if not vector_store.records:
            break
        await asyncio.sleep(0.05)
    assert len(vector_store.records) == 0


async def test_http_embedding_and_rerank_clients_with_mock_transport() -> None:
    embed_batches: list[list[str]] = []

    def embed_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        inputs: list[str] = body["input"]
        embed_batches.append(inputs)
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": idx, "embedding": [0.5, 0.5, 0.5, 0.5]}
                    for idx in range(len(inputs))
                ]
            },
        )

    settings = LlmSettings(
        api_key="sk-test-key",
        base_url="https://api.example.com/v1",
        embedding_model="text-embedding-v4",
        embedding_dimensions=4,
        rerank_model="qwen3-vl-rerank",
        rerank_url="https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(embed_handler)) as mock_http:
        embed_client = OpenAICompatibleEmbeddingClient(
            settings,
            batch_size=2,
            http_client=mock_http,
        )
        vecs = await embed_client.embed_texts(["a", "b", "c"])
        assert len(vecs) == 3
        assert len(embed_batches) == 2
        assert embed_batches == [["a", "b"], ["c"]]

    # Test dimension mismatch raises EmbeddingError.
    def bad_dim_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0, 2.0]}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(bad_dim_handler)) as mock_http:
        embed_client = OpenAICompatibleEmbeddingClient(settings, http_client=mock_http)
        with pytest.raises(EmbeddingError, match="dimension mismatch"):
            await embed_client.embed_query("hello")

    # Test DashScope VL rerank payload & response parsing.
    captured_rerank_body: dict[str, Any] = {}

    def rerank_handler(request: httpx.Request) -> httpx.Response:
        captured_rerank_body.update(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "output": {
                    "results": [
                        {"index": 1, "relevance_score": 0.92},
                        {"index": 0, "relevance_score": 0.41},
                    ]
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(rerank_handler)) as mock_http:
        rerank_client = HttpRerankClient(settings, http_client=mock_http)
        items = await rerank_client.rerank(query="q", documents=["d0", "d1"], top_n=2)
        assert [i.index for i in items] == [1, 0]
        assert captured_rerank_body["input"]["query"] == {"text": "q"}
        assert captured_rerank_body["input"]["documents"] == [{"text": "d0"}, {"text": "d1"}]

    # Test invalid out-of-range rerank index rejected.
    def bad_rerank_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"results": [{"index": 99, "relevance_score": 0.5}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(bad_rerank_handler)) as mock_http:
        rerank_client = HttpRerankClient(settings, http_client=mock_http)
        with pytest.raises(RerankError, match="out-of-range"):
            await rerank_client.rerank(query="q", documents=["only-one"], top_n=1)
