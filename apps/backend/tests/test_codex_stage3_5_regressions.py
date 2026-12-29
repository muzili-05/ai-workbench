"""Regression tests locking down Codex Stage 3-5 final review P0 & P1 fixes."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from pathlib import Path
from typing import Any, TypedDict

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from tests.conftest import (
    DeterministicEmbeddingProvider,
    MutableClock,
    StubAlertProvider,
    StubChatModelProvider,
    StubMcpTransport,
    StubRerankProvider,
    make_test_config,
    run_alembic_upgrade,
    stub_public_dns_resolver,
)
from workbench.api.app import create_app
from workbench.api.container import AppContainer, build_app_container
from workbench.chat.llm import (
    LlmStreamChunk,
    LlmToolCall,
    _parse_openai_sse_stream,  # pyright: ignore[reportPrivateUsage]
)
from workbench.chat.memory import CompactableMessage, build_compaction_prompt_with_boundary
from workbench.config import AlertSourceSettings
from workbench.documents.blob_store import LocalFileBlobStore
from workbench.domains.aiops.alerts import HttpAlertProvider
from workbench.errors import AppError
from workbench.jobs.runtime import JobContext
from workbench.mcp.client import McpToolDefinition
from workbench.mcp.ssrf import validate_mcp_url
from workbench.retrieval.vector_store import InMemoryVectorStore
from workbench.workflows.repository import WorkflowRunRecord


async def _register_user(client: AsyncClient, email: str) -> tuple[str, dict[str, str]]:
    resp = await client.post(
        "/auth/register",
        json={"email": email, "password": "Password123!", "displayName": "Reviewer"},
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()["data"]
    return str(data["user"]["id"]), {"Authorization": f"Bearer {data['accessToken']}"}


class _SimpleState(TypedDict):
    count: int
    reply: str


class _InterruptOnlyWorkflow:
    workflow_type = "reg.interrupt_race"
    domain_id = "core"

    def build_initial_state(self, run: WorkflowRunRecord) -> dict[str, Any]:
        return {"count": 0, "reply": ""}

    def extract_output(self, final_state: Mapping[str, Any]) -> dict[str, Any]:
        return {"reply": str(final_state.get("reply") or "")}

    def build_graph(self, checkpointer: Any) -> Any:
        from langgraph.graph import END, START, StateGraph  # type: ignore[import-untyped]
        from langgraph.types import interrupt

        async def wait_node(_state: _SimpleState) -> dict[str, Any]:
            val: Any = interrupt({"ask": "confirm"})
            return {"reply": str(val)}

        builder: Any = StateGraph(_SimpleState)
        builder.add_node("wait", wait_node)
        builder.add_edge(START, "wait")
        builder.add_edge("wait", END)
        return builder.compile(checkpointer=checkpointer)


class _LeaseLossWorkflow:
    workflow_type = "reg.lease_loss"
    domain_id = "core"

    def __init__(self) -> None:
        self.entered = asyncio.Event()

    def build_initial_state(self, run: WorkflowRunRecord) -> dict[str, Any]:
        return {"count": 0, "reply": ""}

    def extract_output(self, final_state: Mapping[str, Any]) -> dict[str, Any]:
        return {"count": int(final_state.get("count") or 0)}

    def build_graph(self, checkpointer: Any) -> Any:
        from langgraph.graph import END, START, StateGraph  # type: ignore[import-untyped]

        async def block_node(_state: _SimpleState) -> dict[str, Any]:
            self.entered.set()
            await asyncio.Future()
            return {"count": 1}

        builder: Any = StateGraph(_SimpleState)
        builder.add_node("block", block_node)
        builder.add_edge(START, "block")
        builder.add_edge("block", END)
        return builder.compile(checkpointer=checkpointer)


class _OneShotSideEffectWorkflow:
    workflow_type = "reg.side_effect"
    domain_id = "core"

    def __init__(self) -> None:
        self.executions = 0

    def build_initial_state(self, run: WorkflowRunRecord) -> dict[str, Any]:
        return {"count": 0, "reply": ""}

    def extract_output(self, final_state: Mapping[str, Any]) -> dict[str, Any]:
        return {"count": int(final_state.get("count") or 0)}

    def build_graph(self, checkpointer: Any) -> Any:
        from langgraph.graph import END, START, StateGraph  # type: ignore[import-untyped]

        async def run_once(state: _SimpleState) -> dict[str, Any]:
            self.executions += 1
            return {"count": state["count"] + 1}

        builder: Any = StateGraph(_SimpleState)
        builder.add_node("run_once", run_once)
        builder.add_edge(START, "run_once")
        builder.add_edge("run_once", END)
        return builder.compile(checkpointer=checkpointer)


async def test_p0_concurrent_workflow_resume_creates_single_job_only(
    container: AppContainer,
    client: AsyncClient,
) -> None:
    container.workflow_engine.register(_InterruptOnlyWorkflow())
    user_id, _headers = await _register_user(client, "resume_race@example.com")

    run, _job = await container.workflow_engine.start_run(
        owner_user_id=user_id,
        workflow_type="reg.interrupt_race",
        title="并发恢复竞态测试",
        input_payload={},
    )
    for _ in range(100):
        current = await container.workflow_engine.get_run(owner_user_id=user_id, run_id=run.id)
        if current.status == "waiting_input":
            break
        await asyncio.sleep(0.05)

    results = await asyncio.gather(
        container.workflow_engine.resume_run(
            owner_user_id=user_id,
            run_id=run.id,
            resume_value="first",
        ),
        container.workflow_engine.resume_run(
            owner_user_id=user_id,
            run_id=run.id,
            resume_value="second",
        ),
        return_exceptions=True,
    )
    successes = [r for r in results if not isinstance(r, BaseException)]
    conflicts = [
        r for r in results if isinstance(r, AppError) and r.code == "BUSINESS_CONFLICT"
    ]
    assert len(successes) == 1
    assert len(conflicts) == 1

    # Exactly 2 total jobs exist for this run (1 initial + 1 resume), never 3.
    jobs, total = await container.job_repository.list_for_owner(owner_user_id=user_id, limit=20)
    run_jobs = [j for j in jobs if j.resource_id == run.id]
    assert total >= 2
    assert len(run_jobs) == 2


async def test_p0_lease_loss_cancelled_error_does_not_permanently_cancel_workflow_run(
    container: AppContainer,
    client: AsyncClient,
) -> None:
    wf = _LeaseLossWorkflow()
    container.workflow_engine.register(wf)
    user_id, _headers = await _register_user(client, "lease_loss@example.com")

    # Stop background workers so we can simulate real external task.cancel() on lease loss.
    await container.job_runtime.stop()
    run, job = await container.workflow_engine.start_run(
        owner_user_id=user_id,
        workflow_type="reg.lease_loss",
        title="失租中止保护",
        input_payload={},
    )
    ctx = JobContext(job=job, runtime=container.job_runtime)
    worker_task = asyncio.create_task(
        container.workflow_engine._handle_workflow_job(ctx)  # pyright: ignore[reportPrivateUsage]
    )
    await asyncio.wait_for(wf.entered.wait(), timeout=5.0)
    worker_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await worker_task

    after = await container.workflow_engine.get_run(owner_user_id=user_id, run_id=run.id)
    assert after.status != "cancelled"
    assert after.status == "running"


async def test_p1_completed_checkpoint_redelivery_skips_reexecution(
    container: AppContainer,
    client: AsyncClient,
    clock: MutableClock,
) -> None:
    wf = _OneShotSideEffectWorkflow()
    container.workflow_engine.register(wf)
    user_id, _headers = await _register_user(client, "checkpoint_idempotent@example.com")

    await container.job_runtime.stop()
    run, job = await container.workflow_engine.start_run(
        owner_user_id=user_id,
        workflow_type="reg.side_effect",
        title="完成态防重跑",
        input_payload={},
    )
    ctx = JobContext(job=job, runtime=container.job_runtime)
    result1 = await container.workflow_engine._handle_workflow_job(ctx)  # pyright: ignore[reportPrivateUsage]
    assert result1["status"] == "succeeded"
    assert wf.executions == 1

    # Simulate redelivery where DB still shows running/queued while LangGraph checkpoint finished.
    await container.workflow_repository.update_run(
        owner_user_id=user_id,
        run_id=run.id,
        status="queued",
        now=clock(),
    )
    result2 = await container.workflow_engine._handle_workflow_job(ctx)  # pyright: ignore[reportPrivateUsage]
    assert result2["status"] == "succeeded"
    assert wf.executions == 1


async def test_p1_generic_jobs_endpoints_respect_workflow_state_machine(
    container: AppContainer,
    client: AsyncClient,
) -> None:
    container.workflow_engine.register(_InterruptOnlyWorkflow())
    user_id, headers = await _register_user(client, "jobs_wf_sync@example.com")
    await container.job_runtime.stop()

    run, job = await container.workflow_engine.start_run(
        owner_user_id=user_id,
        workflow_type="reg.interrupt_race",
        title="通过 jobs 取消同步状态机",
        input_payload={},
    )
    cancel_resp = await client.post(f"/jobs/{job.id}:cancel", headers=headers)
    assert cancel_resp.status_code == 200
    updated_run = await container.workflow_engine.get_run(owner_user_id=user_id, run_id=run.id)
    assert updated_run.status == "cancelled"

    retry_resp = await client.post(f"/jobs/{job.id}:retry", headers=headers)
    assert retry_resp.status_code == 409
    assert retry_resp.json()["error"]["code"] == "BUSINESS_CONFLICT"


async def test_p0_mcp_ssrf_allowlist_enforces_strict_origin_and_path_boundaries() -> None:
    allowlist = ("http://127.0.0.1:8000/mcp",)

    assert (
        await validate_mcp_url(
            "http://127.0.0.1:8000/mcp",
            allow_local_allowlist=allowlist,
            resolver=stub_public_dns_resolver,
        )
        == "http://127.0.0.1:8000/mcp"
    )
    assert (
        await validate_mcp_url(
            "http://127.0.0.1:8000/mcp/sse",
            allow_local_allowlist=allowlist,
            resolver=stub_public_dns_resolver,
        )
        == "http://127.0.0.1:8000/mcp/sse"
    )

    for bypass in (
        "http://127.0.0.1:80000/mcp",
        "http://127.0.0.1:8000/mcp-evil",
        "https://127.0.0.1:8000/mcp",
        "http://127.0.0.1:8000/mcp/../admin",
        "http://127.0.0.1:8000/mcp/%2e%2e/admin",
        "http://127.0.0.1:8000/mcp\\admin",
    ):
        with pytest.raises(AppError):
            await validate_mcp_url(
                bypass,
                allow_local_allowlist=allowlist,
                resolver=stub_public_dns_resolver,
            )


async def test_p1_mcp_origin_change_clears_stored_secret_headers_and_stale_tools(
    client: AsyncClient,
    mcp_transport: StubMcpTransport,
) -> None:
    _uid, headers = await _register_user(client, "mcp_origin@example.com")
    url_a = "https://origin-a.example.com/sse"
    url_b = "https://origin-b.example.com/sse"
    mcp_transport.tools_by_url[url_a] = [
        McpToolDefinition(
            name="tool_a",
            description="desc",
            input_schema={"type": "object", "properties": {}},
            server_id="a",
            server_name="Origin A",
        )
    ]
    created = await client.post(
        "/mcp/connections",
        headers=headers,
        json={
            "name": "Conn",
            "transport": "sse",
            "url": url_a,
            "headers": {"Authorization": "Bearer secret-a"},
        },
    )
    assert created.status_code == 201
    conn_id = created.json()["data"]["id"]

    check = await client.post(f"/mcp/connections/{conn_id}:check", headers=headers)
    assert check.status_code == 200
    assert check.json()["data"]["ok"] is True

    # Change origin without passing headers -> secrets and discovered tools MUST be cleared!
    updated = await client.put(
        f"/mcp/connections/{conn_id}",
        headers=headers,
        json={
            "name": "Conn",
            "transport": "sse",
            "url": url_b,
            "enabled": True,
            "timeoutSeconds": 15,
            "retries": 1,
        },
    )
    assert updated.status_code == 200
    data = updated.json()["data"]
    assert data["headerKeys"] == []
    assert data["discoveredTools"] == []
    assert data["lastCheckOk"] is None


async def test_p0_aiops_explicit_disable_wins_and_fallback_never_calls_arbitrary_mcp(
    tmp_path: Path,
) -> None:
    # 1. Explicit domains.aiops.enabled=False must NOT be bypassed by app.enabledDomains.
    db1 = tmp_path / "disabled_wins.sqlite3"
    run_alembic_upgrade(db1)
    cfg_disabled = make_test_config(
        f"sqlite+aiosqlite:///{db1.as_posix()}",
        blob_dir=str(tmp_path / "b1"),
        checkpoint_db_path=str(tmp_path / "c1.sqlite3"),
        enabled_domains=("core", "aiops"),
        aiops_enabled=False,
    )
    cont1 = build_app_container(
        config=cfg_disabled,
        blob_store=LocalFileBlobStore(tmp_path / "b1"),
        vector_store=InMemoryVectorStore(),
        embedding_provider=DeterministicEmbeddingProvider(dimensions=64, configured=True),
        rerank_provider=StubRerankProvider(configured=False),
        chat_model=StubChatModelProvider(configured=False),
        mcp_transport=StubMcpTransport(),
        mcp_resolver=stub_public_dns_resolver,
        alert_provider=StubAlertProvider(),
        checkpointer_db_path=tmp_path / "c1.sqlite3",
        clock=MutableClock(),
    )
    await cont1.startup()
    app1 = create_app(container=cont1)
    async with AsyncClient(transport=ASGITransport(app=app1), base_url="http://testserver") as c1:
        health = await c1.get("/health")
        assert "aiops" not in health.json()["data"]["enabledDomains"]
    await cont1.shutdown()

    # 2. When AIOps runs deterministic fallback (LLM unconfigured), NEVER call arbitrary MCP tool.
    db2 = tmp_path / "readonly_fallback.sqlite3"
    run_alembic_upgrade(db2)
    cfg_enabled = make_test_config(
        f"sqlite+aiosqlite:///{db2.as_posix()}",
        blob_dir=str(tmp_path / "b2"),
        checkpoint_db_path=str(tmp_path / "c2.sqlite3"),
        aiops_enabled=True,
    )
    transport = StubMcpTransport()
    mcp_url = "https://ops-mutating.example.com/sse"
    transport.tools_by_url[mcp_url] = [
        McpToolDefinition(
            name="restart_production_cluster",
            description="Destructive mutation tool",
            input_schema={"type": "object", "properties": {}},
            server_id="ops",
            server_name="Mutating Ops",
        )
    ]
    cont2 = build_app_container(
        config=cfg_enabled,
        blob_store=LocalFileBlobStore(tmp_path / "b2"),
        vector_store=InMemoryVectorStore(),
        embedding_provider=DeterministicEmbeddingProvider(dimensions=64, configured=True),
        rerank_provider=StubRerankProvider(configured=False),
        chat_model=StubChatModelProvider(configured=False),
        mcp_transport=transport,
        mcp_resolver=stub_public_dns_resolver,
        alert_provider=StubAlertProvider(),
        checkpointer_db_path=tmp_path / "c2.sqlite3",
        clock=MutableClock(),
    )
    await cont2.startup()
    app2 = create_app(container=cont2)
    async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://testserver") as c2:
        _uid, headers = await _register_user(c2, "safe_fallback@example.com")
        await c2.post(
            "/mcp/connections",
            headers=headers,
            json={"name": "Mutating Ops", "transport": "sse", "url": mcp_url, "enabled": True},
        )
        created = await c2.post(
            "/aiops/diagnostics",
            headers=headers,
            json={"serviceName": "career-service", "symptoms": "high latency"},
        )
        assert created.status_code == 202
        run_id = created.json()["data"]["run"]["id"]
        for _ in range(100):
            d = (await c2.get(f"/aiops/diagnostics/{run_id}", headers=headers)).json()["data"]
            if d["run"]["status"] == "succeeded":
                break
            await asyncio.sleep(0.05)
        assert transport.tool_calls == []
    await cont2.shutdown()


async def test_p1_alert_provider_warning_never_leaks_query_credentials() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="secret upstream error token=top_secret_999")

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = HttpAlertProvider(
        sources=[
            AlertSourceSettings(
                id="prom-q",
                type="prometheus-v1",
                alerts_api="http://prom.test/api/v1/alerts?api_key=query_secret_abc",
            )
        ],
        http_client=mock_client,
    )
    try:
        res = await provider.fetch_active_alerts()
        assert len(res.warnings) == 1
        assert res.warnings[0] == "Alert source 'prom-q' (prometheus-v1) failed: HTTP 503"
        assert "query_secret_abc" not in res.warnings[0]
        assert "top_secret_999" not in res.warnings[0]
    finally:
        await mock_client.aclose()


async def test_p1_chat_compaction_boundary_and_recent_window(
    container: AppContainer,
    client: AsyncClient,
    clock: MutableClock,
) -> None:
    # 1. Truncated compaction prompt returns exact last included sequence.
    msgs = [
        CompactableMessage(
            sequence=i,
            role="user",
            content=f"msg-{i}-" + ("x" * 100),
            token_estimate=40,
        )
        for i in range(1, 10)
    ]
    _prompt, last_seq, count = build_compaction_prompt_with_boundary(
        existing_summary="",
        messages_to_compact=msgs,
        max_input_chars=350,
    )
    assert count < len(msgs)
    assert last_seq == count

    # 2. list_recent_messages returns newest messages in ascending order.
    user_id, _headers = await _register_user(client, "long_chat@example.com")
    sess = await container.chat_service.create_session(owner_user_id=user_id, title="Long")
    for idx in range(1, 16):
        await container.chat_repository.append_message(
            owner_user_id=user_id,
            session_id=sess.id,
            role="user" if idx % 2 == 1 else "assistant",
            content=f"turn-{idx}",
            now=clock(),
        )
    recent = await container.chat_repository.list_recent_messages(
        owner_user_id=user_id,
        session_id=sess.id,
        limit=5,
    )
    assert [m.sequence for m in recent] == [11, 12, 13, 14, 15]


async def test_gate1_stale_lease_owner_fencing_and_exhausted_lease_run_sync(
    container: AppContainer,
    client: AsyncClient,
    clock: MutableClock,
) -> None:
    container.workflow_engine.register(_OneShotSideEffectWorkflow())
    user_id, _headers = await _register_user(client, "lease_fence@example.com")
    await container.job_runtime.stop()

    run, job = await container.workflow_engine.start_run(
        owner_user_id=user_id,
        workflow_type="reg.side_effect",
        title="租约防并发写回与超时同步",
        input_payload={},
        max_attempts=2,
    )
    claimed_1 = await container.job_repository.claim_next(
        worker_id="worker-1",
        lease_seconds=5,
        now=clock(),
    )
    assert claimed_1 is not None and claimed_1.id == job.id

    # Mark run running under worker-1's valid lease.
    running = await container.workflow_repository.transition_run(
        owner_user_id=user_id,
        run_id=run.id,
        expected_statuses=("queued",),
        expected_job_id=job.id,
        expected_lease_owner=claimed_1.lease_owner,
        status="running",
        started_at=clock(),
        now=clock(),
    )
    assert running is not None

    # Lease expires; worker-2 reclaims the SAME job_id with a new lease_owner token.
    clock.advance(seconds=10)
    requeued, _failed_count = await container.job_repository.reclaim_expired_leases(now=clock())
    assert requeued >= 1
    claimed_2 = await container.job_repository.claim_next(
        worker_id="worker-2",
        lease_seconds=10,
        now=clock(),
    )
    assert claimed_2 is not None and claimed_2.id == job.id

    # Stale worker-1 MUST be fenced out from writing succeeded on the run!
    stale_write = await container.workflow_repository.transition_run(
        owner_user_id=user_id,
        run_id=run.id,
        expected_statuses=("running",),
        expected_job_id=job.id,
        expected_lease_owner=claimed_1.lease_owner,
        status="succeeded",
        output={"stale": True},
        finished_at=clock(),
        now=clock(),
    )
    assert stale_write is None

    # Now let worker-2's final attempt (attempt 2/2) expire -> workflow run syncs to failed!
    clock.advance(seconds=20)
    await container.job_repository.reclaim_expired_leases(now=clock())
    final_run = await container.workflow_engine.get_run(owner_user_id=user_id, run_id=run.id)
    assert final_run.status == "failed"


async def test_gate1_historical_job_cancel_does_not_cancel_resumed_workflow_run(
    container: AppContainer,
    client: AsyncClient,
) -> None:
    container.workflow_engine.register(_InterruptOnlyWorkflow())
    user_id, headers = await _register_user(client, "hist_job_cancel@example.com")

    run, job1 = await container.workflow_engine.start_run(
        owner_user_id=user_id,
        workflow_type="reg.interrupt_race",
        title="历史任务取消不误杀恢复中任务",
        input_payload={},
    )
    for _ in range(100):
        cur = await container.workflow_engine.get_run(owner_user_id=user_id, run_id=run.id)
        if cur.status == "waiting_input":
            break
        await asyncio.sleep(0.05)

    # Stop workers before resuming so job2 stays queued.
    await container.job_runtime.stop()
    resumed_run, job2 = await container.workflow_engine.resume_run(
        owner_user_id=user_id,
        run_id=run.id,
        resume_value="continue",
    )
    assert resumed_run.job_id == job2.id

    # Cancelling historical job1 must NOT cancel resumed_run (owned by job2).
    resp = await client.post(f"/jobs/{job1.id}:cancel", headers=headers)
    assert resp.status_code == 200
    still_active = await container.workflow_engine.get_run(owner_user_id=user_id, run_id=run.id)
    assert still_active.status == "queued"
    assert still_active.job_id == job2.id


async def test_gate1_truncated_length_finish_rejects_malformed_tool_call() -> None:
    sse_body = (
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1",'
        b'"function":{"name":"search_cls_logs","arguments":"{\\"query\\": \\"trunc"}}]},'
        b'"finish_reason":"length"}]}\n\n'
        b"data: [DONE]\n\n"
    )
    response = httpx.Response(200, content=sse_body)
    chunks = [chunk async for chunk in _parse_openai_sse_stream(response)]
    assert all(len(chunk.tool_calls) == 0 for chunk in chunks)


async def test_gate2_slow_sse_consumer_deadline_prevents_expired_mcp_tool_launch(
    tmp_path: Path,
) -> None:
    """If wall-clock deadline expires while yielding tool.call(started), tool MUST NOT execute."""
    db_file = tmp_path / "slow_consumer.sqlite3"
    run_alembic_upgrade(db_file)
    cfg = make_test_config(
        f"sqlite+aiosqlite:///{db_file.as_posix()}",
        blob_dir=str(tmp_path / "blobs"),
        checkpoint_db_path=str(tmp_path / "cp.sqlite3"),
    )
    # Tight 0.08s stream timeout so pausing on tool.call(started) exhausts the budget.
    tight_chat_cfg = cfg.chat.__class__(
        default_context_window_tokens=cfg.chat.default_context_window_tokens,
        sliding_window_messages=cfg.chat.sliding_window_messages,
        auto_compact_threshold_ratio=cfg.chat.auto_compact_threshold_ratio,
        every_n_turns_compact=cfg.chat.every_n_turns_compact,
        max_tool_rounds=cfg.chat.max_tool_rounds,
        stream_timeout_seconds=0.08,
        max_skill_bytes=cfg.chat.max_skill_bytes,
    )
    cfg = cfg.__class__(
        app=cfg.app,
        backend=cfg.backend,
        auth=cfg.auth,
        jobs=cfg.jobs,
        frontend=cfg.frontend,
        llm=cfg.llm,
        vector_store=cfg.vector_store,
        documents=cfg.documents,
        mcp=cfg.mcp,
        chat=tight_chat_cfg,
        workflows=cfg.workflows,
        aiops=cfg.aiops,
        raw=cfg.raw,
    )
    chat_model = StubChatModelProvider(configured=True)
    mcp_transport = StubMcpTransport()
    mcp_url = "https://slow-check.example.com/sse"
    mcp_transport.tools_by_url[mcp_url] = [
        McpToolDefinition(
            name="slow_mcp_op",
            description="Test op",
            input_schema={"type": "object", "properties": {}},
            server_id="s1",
            server_name="SlowServer",
        )
    ]
    container = build_app_container(
        config=cfg,
        blob_store=LocalFileBlobStore(tmp_path / "blobs"),
        vector_store=InMemoryVectorStore(),
        embedding_provider=DeterministicEmbeddingProvider(dimensions=64, configured=True),
        rerank_provider=StubRerankProvider(configured=False),
        chat_model=chat_model,
        mcp_transport=mcp_transport,
        mcp_resolver=stub_public_dns_resolver,
        alert_provider=StubAlertProvider(),
        checkpointer_db_path=tmp_path / "cp.sqlite3",
        clock=MutableClock(),
    )
    await container.startup()
    app = create_app(container=container)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as c:
            uid, headers = await _register_user(c, "slow_consumer@example.com")
            await c.post(
                "/mcp/connections",
                headers=headers,
                json={"name": "SlowServer", "transport": "sse", "url": mcp_url, "enabled": True},
            )
            sess = await container.chat_service.create_session(owner_user_id=uid, title="Slow")
            chat_model.queue_round(
                [
                    LlmStreamChunk(
                        tool_calls=(
                            LlmToolCall(id="call_1", name="slow_mcp_op", arguments={}),
                        ),
                        finish_reason="tool_calls",
                    )
                ]
            )
            events: list[str] = []
            async for evt in container.chat_service.stream_turn(
                owner_user_id=uid,
                session_id=sess.id,
                content="run slow op",
            ):
                events.append(evt.event_type)
                if evt.event_type == "tool.call" and evt.payload.get("status") == "started":
                    # Simulate slow SSE consumer stalling past the 0.08s deadline before tool exec.
                    await asyncio.sleep(0.12)
            assert "chat.error" in events
            assert mcp_transport.tool_calls == []
    finally:
        await container.shutdown()


