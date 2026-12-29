"""Stage 4 tests: LangGraph durable engine (interrupt/resume & crash recovery) and AIOps domain."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, TypedDict

import httpx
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
from workbench.config import AlertSourceSettings
from workbench.documents.blob_store import LocalFileBlobStore
from workbench.domains.aiops.alerts import ActiveAlert, HttpAlertProvider
from workbench.mcp.client import McpServerConfig, McpToolDefinition
from workbench.retrieval.vector_store import InMemoryVectorStore
from workbench.workflows.engine import get_active_workflow_bridge
from workbench.workflows.repository import WorkflowRunRecord


async def _register_and_headers(client: AsyncClient, email: str) -> tuple[str, dict[str, str]]:
    resp = await client.post(
        "/auth/register",
        json={"email": email, "password": "Password123!", "displayName": email.split("@")[0]},
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()["data"]
    return str(data["user"]["id"]), {"Authorization": f"Bearer {data['accessToken']}"}


async def _wait_for_run_status(
    client: AsyncClient,
    headers: dict[str, str],
    run_id: str,
    target_statuses: set[str],
    *,
    timeout_seconds: float = 10.0,
) -> dict[str, Any]:
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    while asyncio.get_running_loop().time() < deadline:
        resp = await client.get(f"/workflows/runs/{run_id}", headers=headers)
        assert resp.status_code == 200, resp.text
        detail = resp.json()["data"]
        if detail["run"]["status"] in target_statuses:
            return detail
        await asyncio.sleep(0.05)
    raise AssertionError(f"Workflow run {run_id} did not reach {target_statuses} in time.")


def _parse_sse_events(raw_text: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for block in raw_text.strip().split("\n\n"):
        if not block.strip():
            continue
        event_type = ""
        data_line = ""
        for line in block.splitlines():
            if line.startswith("event: "):
                event_type = line[len("event: ") :].strip()
            elif line.startswith("data: "):
                data_line = line[len("data: ") :].strip()
        if data_line:
            payload = json.loads(data_line)
            events.append({"event": event_type, "envelope": payload})
    return events


class _InteractiveState(TypedDict):
    prompt: str
    answer: str
    score: int


class _MockInterviewWorkflow:
    """Generic LangGraph interrupt/resume workflow proving Stage 6 ResumeAI foundation."""

    workflow_type = "demo.interactive_interview"
    domain_id = "core"

    def build_initial_state(self, run: WorkflowRunRecord) -> dict[str, Any]:
        return {
            "prompt": str(run.input.get("question") or "请介绍一个高并发架构案例"),
            "answer": "",
            "score": 0,
        }

    def extract_output(self, final_state: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "answer": str(final_state.get("answer") or ""),
            "score": int(final_state.get("score") or 0),
        }

    def build_graph(self, checkpointer: Any) -> Any:
        from langgraph.graph import END, START, StateGraph  # type: ignore[import-untyped]
        from langgraph.types import interrupt

        async def ask_node(state: _InteractiveState) -> dict[str, Any]:
            bridge = get_active_workflow_bridge()
            await bridge.record_step(
                step_id=f"step_{bridge.run.id}_ask",
                step_index=1,
                node_name="ask",
                title="等待用户作答",
                status="running",
            )
            user_reply: Any = interrupt({"question": state["prompt"], "round": 1})
            answer_text = str(user_reply)
            await bridge.record_step(
                step_id=f"step_{bridge.run.id}_ask",
                step_index=1,
                node_name="ask",
                title="已接收用户作答",
                status="succeeded",
                output_payload={"answer": answer_text},
                finished=True,
            )
            return {"answer": answer_text}

        async def evaluate_node(state: _InteractiveState) -> dict[str, Any]:
            bridge = get_active_workflow_bridge()
            score = 92 if "Redis" in state["answer"] else 70
            await bridge.save_report(
                title="面试评估报告",
                markdown_content=f"# 评估\n\n- 回答: {state['answer']}\n- 得分: {score}\n",
                structured={"score": score, "answer": state["answer"]},
            )
            return {"score": score}

        builder: Any = StateGraph(_InteractiveState)
        builder.add_node("ask", ask_node)
        builder.add_node("evaluate", evaluate_node)
        builder.add_edge(START, "ask")
        builder.add_edge("ask", "evaluate")
        builder.add_edge("evaluate", END)
        return builder.compile(checkpointer=checkpointer)


class _CrashResumeState(TypedDict):
    value: int
    done: bool


class _CrashOnceWorkflow:
    """Two-node workflow failing once on node 2 to verify real AsyncSqliteSaver crash recovery."""

    workflow_type = "demo.crash_resume"
    domain_id = "core"

    def __init__(self) -> None:
        self.node1_calls = 0
        self.node2_calls = 0

    def build_initial_state(self, run: WorkflowRunRecord) -> dict[str, Any]:
        return {"value": int(run.input.get("seed") or 10), "done": False}

    def extract_output(self, final_state: Mapping[str, Any]) -> dict[str, Any]:
        return {"value": int(final_state.get("value") or 0), "done": bool(final_state.get("done"))}

    def build_graph(self, checkpointer: Any) -> Any:
        from langgraph.graph import END, START, StateGraph  # type: ignore[import-untyped]

        async def node1(state: _CrashResumeState) -> dict[str, Any]:
            self.node1_calls += 1
            return {"value": state["value"] + 5}

        async def node2(state: _CrashResumeState) -> dict[str, Any]:
            self.node2_calls += 1
            if self.node2_calls == 1:
                raise RuntimeError("Simulated worker crash in node2")
            return {"value": state["value"] * 2, "done": True}

        builder: Any = StateGraph(_CrashResumeState)
        builder.add_node("node1", node1)
        builder.add_node("node2", node2)
        builder.add_edge(START, "node1")
        builder.add_edge("node1", "node2")
        builder.add_edge("node2", END)
        return builder.compile(checkpointer=checkpointer)


async def test_generic_workflow_interrupt_and_resume_with_owner_isolation(
    container: AppContainer,
    client: AsyncClient,
) -> None:
    container.workflow_engine.register(_MockInterviewWorkflow())
    user_a_id, headers_a = await _register_and_headers(client, "alice_wf@example.com")
    _user_b_id, headers_b = await _register_and_headers(client, "bob_wf@example.com")

    run, _job = await container.workflow_engine.start_run(
        owner_user_id=user_a_id,
        workflow_type="demo.interactive_interview",
        title="后端高并发模拟面试",
        input_payload={"question": "请描述你如何设计秒杀限流？"},
    )

    waiting = await _wait_for_run_status(client, headers_a, run.id, {"waiting_input"})
    assert waiting["run"]["interruptPayload"] == {
        "question": "请描述你如何设计秒杀限流？",
        "round": 1,
    }

    # SSE stream from initial job includes workflow.interrupt event.
    stream_resp = await client.get(f"/workflows/runs/{run.id}:stream", headers=headers_a)
    assert stream_resp.status_code == 200
    events = _parse_sse_events(stream_resp.text)
    event_types = [evt["event"] for evt in events]
    assert "workflow.interrupt" in event_types

    # Strict cross-user isolation on detail, stream, resume, cancel.
    assert (await client.get(f"/workflows/runs/{run.id}", headers=headers_b)).status_code == 404
    assert (
        await client.get(f"/workflows/runs/{run.id}:stream", headers=headers_b)
    ).status_code == 404
    assert (
        await client.post(
            f"/workflows/runs/{run.id}:resume",
            json={"resumeValue": "hijack"},
            headers=headers_b,
        )
    ).status_code == 404
    assert (
        await client.post(f"/workflows/runs/{run.id}:cancel", headers=headers_b)
    ).status_code == 404

    # Resume with user's answer via real LangGraph Command(resume=...).
    resume_resp = await client.post(
        f"/workflows/runs/{run.id}:resume",
        json={"resumeValue": "采用 Redis 令牌桶 + Kafka 削峰填谷，峰值 10w QPS"},
        headers=headers_a,
    )
    assert resume_resp.status_code == 202, resume_resp.text

    completed = await _wait_for_run_status(client, headers_a, run.id, {"succeeded"})
    assert completed["run"]["interruptPayload"] is None
    assert completed["run"]["output"] == {
        "answer": "采用 Redis 令牌桶 + Kafka 削峰填谷，峰值 10w QPS",
        "score": 92,
    }
    assert completed["report"] is not None
    assert completed["report"]["structured"]["score"] == 92
    assert any(ev["sourceType"] == "user_input" for ev in completed["evidence"])

    # Resuming a completed workflow must fail with 409 BUSINESS_CONFLICT.
    conflict = await client.post(
        f"/workflows/runs/{run.id}:resume",
        json={"resumeValue": "again"},
        headers=headers_a,
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "BUSINESS_CONFLICT"


async def test_langgraph_async_sqlite_checkpointer_crash_resume_skips_completed_nodes(
    container: AppContainer,
    client: AsyncClient,
    clock: MutableClock,
) -> None:
    workflow = _CrashOnceWorkflow()
    container.workflow_engine.register(workflow)
    user_id, headers = await _register_and_headers(client, "crash_resume@example.com")

    run, _job = await container.workflow_engine.start_run(
        owner_user_id=user_id,
        workflow_type="demo.crash_resume",
        title="断点恢复验证",
        input_payload={"seed": 10},
        max_attempts=2,
    )

    # Wait for attempt 1 to fail in node2 and return to queued retry state.
    deadline = asyncio.get_running_loop().time() + 8.0
    while asyncio.get_running_loop().time() < deadline:
        resp = await client.get(f"/workflows/runs/{run.id}", headers=headers)
        assert resp.status_code == 200
        run_data = resp.json()["data"]["run"]
        if workflow.node2_calls >= 1 and run_data["status"] == "queued":
            break
        await asyncio.sleep(0.05)
    assert workflow.node1_calls == 1
    assert workflow.node2_calls == 1

    # Advance frozen MutableClock past retry backoff so attempt 2 runs immediately.
    clock.advance(seconds=10)
    container.job_runtime.notify_new_work()

    detail = await _wait_for_run_status(
        client,
        headers,
        run.id,
        {"succeeded"},
        timeout_seconds=10.0,
    )
    assert detail["run"]["output"] == {"value": 30, "done": True}
    assert workflow.node1_calls == 1
    assert workflow.node2_calls == 2


async def test_aiops_domain_is_disabled_by_default(client: AsyncClient) -> None:
    health = await client.get("/health")
    assert health.status_code == 200
    assert "aiops" not in health.json()["data"]["enabledDomains"]

    _uid, headers = await _register_and_headers(client, "disabled_aiops@example.com")
    alerts_resp = await client.get("/aiops/alerts/active", headers=headers)
    assert alerts_resp.status_code == 503
    assert alerts_resp.json()["error"]["code"] == "SYSTEM_UNAVAILABLE"

    diag_resp = await client.post(
        "/aiops/diagnostics",
        json={"serviceName": "checkout", "symptoms": "502 errors"},
        headers=headers,
    )
    assert diag_resp.status_code == 503
    assert diag_resp.json()["error"]["code"] == "SYSTEM_UNAVAILABLE"


async def test_http_alert_provider_polls_prometheus_and_alertmanager_with_degradation() -> None:
    seen_auth_headers: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("authorization")
        if auth:
            seen_auth_headers.append(auth)
        url = str(request.url)
        if "prom.test" in url:
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": {
                        "alerts": [
                            {
                                "labels": {
                                    "alertname": "CheckoutHigh5xx",
                                    "severity": "critical",
                                    "service": "checkout-api",
                                },
                                "annotations": {"summary": "5xx rate 12%"},
                                "state": "firing",
                                "activeAt": "2026-01-04T01:00:00Z",
                            },
                            {
                                "labels": {"alertname": "ResolvedNoise", "severity": "info"},
                                "annotations": {"summary": "ignored"},
                                "state": "inactive",
                            },
                        ]
                    },
                },
            )
        if "am.test" in url:
            return httpx.Response(
                200,
                json=[
                    {
                        "fingerprint": "am_fp_1",
                        "labels": {
                            "alertname": "RedisLatencyHigh",
                            "severity": "warning",
                            "app": "redis-cluster",
                        },
                        "annotations": {"description": "p99 > 80ms"},
                        "status": {"state": "active"},
                        "startsAt": "2026-01-04T01:02:00Z",
                    },
                    {
                        "fingerprint": "am_fp_suppressed",
                        "labels": {"alertname": "SilencedAlert", "severity": "warning"},
                        "annotations": {},
                        "status": {"state": "suppressed"},
                    },
                ],
            )
        return httpx.Response(503, text="upstream down for super-secret-pass")

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = HttpAlertProvider(
        sources=[
            AlertSourceSettings(
                id="prom-prod",
                type="prometheus-v1",
                alerts_api="http://prom.test/api/v1/alerts",
                username="ops",
                password="secret-password-123",
            ),
            AlertSourceSettings(
                id="am-prod",
                type="alertmanager-v2",
                alerts_api="http://am.test/api/v2/alerts",
            ),
            AlertSourceSettings(
                id="dead-source",
                type="prometheus-v1",
                alerts_api="http://dead.test/api/v1/alerts",
                username="ops",
                password="super-secret-pass",
            ),
        ],
        http_client=mock_client,
    )
    try:
        result = await provider.fetch_active_alerts()
        assert len(result.alerts) == 2
        assert result.alerts[0].name == "CheckoutHigh5xx"
        assert result.alerts[0].severity == "critical"
        assert result.alerts[0].service == "checkout-api"
        assert result.alerts[1].name == "RedisLatencyHigh"
        assert result.alerts[1].service == "redis-cluster"
        assert len(result.warnings) == 1
        assert "dead-source" in result.warnings[0]
        assert "super-secret-pass" not in result.warnings[0]
        assert len(seen_auth_headers) >= 1
    finally:
        await mock_client.aclose()


async def _build_aiops_test_app(
    tmp_path: Path,
    *,
    chat_configured: bool = True,
) -> tuple[AppContainer, AsyncClient, StubChatModelProvider, StubMcpTransport, StubAlertProvider]:
    db_file = tmp_path / "aiops_stage4.sqlite3"
    run_alembic_upgrade(db_file)
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    blob_root = tmp_path / "blobs"
    checkpoint_db = tmp_path / "checkpoints.sqlite3"
    cfg = make_test_config(
        db_url,
        blob_dir=str(blob_root),
        checkpoint_db_path=str(checkpoint_db),
        aiops_enabled=True,
    )
    chat_model = StubChatModelProvider(configured=chat_configured)
    mcp_transport = StubMcpTransport()
    alert_provider = StubAlertProvider(
        alerts=[
            ActiveAlert(
                fingerprint="fp_checkout_5xx",
                source_id="prom-prod",
                source_type="prometheus-v1",
                name="CheckoutRedisTimeout",
                severity="critical",
                status="firing",
                service="checkout-api",
                summary="checkout-api Redis pool timeout errors spiked to 18%",
                labels={"alertname": "CheckoutRedisTimeout", "service": "checkout-api"},
                annotations={"summary": "Redis pool timeout errors spiked"},
                starts_at="2026-01-04T02:00:00Z",
            )
        ]
    )
    built = build_app_container(
        config=cfg,
        blob_store=LocalFileBlobStore(blob_root),
        vector_store=InMemoryVectorStore(),
        embedding_provider=DeterministicEmbeddingProvider(dimensions=64, configured=True),
        rerank_provider=StubRerankProvider(configured=False),
        chat_model=chat_model,
        mcp_transport=mcp_transport,
        mcp_resolver=stub_public_dns_resolver,
        alert_provider=alert_provider,
        checkpointer_db_path=checkpoint_db,
        clock=MutableClock(),
    )
    await built.startup()
    app = create_app(container=built)
    client = AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://testserver")
    return built, client, chat_model, mcp_transport, alert_provider


async def test_aiops_end_to_end_replan_mcp_audit_sse_and_save_to_knowledge(
    tmp_path: Path,
) -> None:
    container, client, chat_model, mcp_transport, _alerts = await _build_aiops_test_app(tmp_path)
    try:
        health = await client.get("/health")
        assert health.status_code == 200
        assert "aiops" in health.json()["data"]["enabledDomains"]

        _user_a, headers_a = await _register_and_headers(client, "sre_alice@example.com")
        _user_b, headers_b = await _register_and_headers(client, "sre_bob@example.com")

        # 1. Fetch active alerts via AIOps endpoint.
        alerts_resp = await client.get("/aiops/alerts/active", headers=headers_a)
        assert alerts_resp.status_code == 200
        active_alert = alerts_resp.json()["data"]["alerts"][0]
        assert active_alert["name"] == "CheckoutRedisTimeout"

        # 2. Seed an SOP document into Stage 2 knowledge base and wait for indexing.
        kbs_resp = await client.get("/knowledge-bases", headers=headers_a)
        kb_id = kbs_resp.json()["data"]["items"][0]["id"]
        sop_content = (
            "# Checkout Redis 连接池排障 SOP\n\n"
            "## 症状\ncheckout-api 出现 RedisPoolExhaustedTimeout 错误。\n\n"
            "## 处置\n检查 Redis max_connections 配置并执行连接池扩容与限流保护。\n"
        ).encode()
        upload_resp = await client.post(
            f"/knowledge-bases/{kb_id}/documents",
            data={"knowledgeType": "sop", "autoIndex": "true"},
            files={"file": ("redis-pool-sop.md", sop_content, "text/markdown")},
            headers=headers_a,
        )
        assert upload_resp.status_code == 201, upload_resp.text
        index_job_id = upload_resp.json()["data"]["job"]["id"]
        for _ in range(100):
            j = (await client.get(f"/jobs/{index_job_id}", headers=headers_a)).json()["data"]
            if j["status"] == "succeeded":
                break
            await asyncio.sleep(0.05)

        # 3. Register a user-owned CLS MCP connection.
        mcp_url = "https://cls-mcp.example.com/sse"
        mcp_transport.tools_by_url[mcp_url] = [
            McpToolDefinition(
                name="search_cls_logs",
                description="Query CLS service error logs",
                input_schema={"type": "object", "properties": {"query": {"type": "string"}}},
                server_id="cls",
                server_name="CLS Logs",
            )
        ]

        def _fake_cls_call(
            _server: McpServerConfig,
            _tool: str,
            args: Mapping[str, Any],
        ) -> str:
            return (
                f"CLS hit for {args.get('query')}: "
                "ERROR checkout-api RedisPoolExhaustedTimeout active_conns=200/200"
            )

        mcp_transport.call_handler = _fake_cls_call
        mcp_resp = await client.post(
            "/mcp/connections",
            json={
                "name": "CLS Logs",
                "transport": "sse",
                "url": mcp_url,
                "enabled": True,
            },
            headers=headers_a,
        )
        assert mcp_resp.status_code == 201, mcp_resp.text

        # 4. Script Planner -> Replanner (dynamic replan!) -> Replanner (report) -> Reporter.
        chat_model.queue_complete_text(
            json.dumps(
                {
                    "steps": [
                        {
                            "title": "查询 checkout-api 近期 CLS 错误日志",
                            "toolName": "search_cls_logs",
                            "arguments": {"query": "checkout-api timeout"},
                            "rationale": "核实实时日志报错类型",
                        }
                    ]
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "action": "replan",
                    "reason": "CLS 日志确认出现 RedisPoolExhaustedTimeout，追加专项知识库 SOP 检索",
                    "additionalSteps": [
                        {
                            "title": "按精确错误码检索 Redis 连接池扩容 SOP",
                            "toolName": "knowledge_retrieval",
                            "arguments": {
                                "query": "RedisPoolExhaustedTimeout 连接池扩容",
                                "topK": 3,
                            },
                            "rationale": "定位标准处置流程",
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {"action": "report", "reason": "日志与 SOP 证据链完整，进入报告阶段"},
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "rootCause": (
                        "checkout-api Redis 连接池耗尽 (active_conns=200/200) 引发超时雪崩"
                    ),
                    "remediation": [
                        "将 checkout-api Redis 连接池上限扩容并开启超时熔断",
                        "核查慢查询并释放泄漏连接",
                    ],
                    "severity": "critical",
                    "confidence": 0.93,
                    "summary": "CLS 日志与内部 SOP 交叉验证确认 Redis 连接池耗尽。",
                },
                ensure_ascii=False,
            ),
        )

        # 5. Launch AIOps diagnosis.
        create_resp = await client.post(
            "/aiops/diagnostics",
            json={"alert": active_alert},
            headers=headers_a,
        )
        assert create_resp.status_code == 202, create_resp.text
        run_id = create_resp.json()["data"]["run"]["id"]

        detail = await _wait_for_run_status(client, headers_a, run_id, {"succeeded"})
        assert detail["run"]["domainId"] == "aiops"
        assert detail["run"]["output"]["replanRounds"] == 2
        assert detail["run"]["output"]["executedStepCount"] == 2

        # Verify dynamically replanned step was executed alongside MCP log step.
        executed_tools = [s["toolName"] for s in detail["steps"] if s["nodeName"] == "executor"]
        assert executed_tools == ["search_cls_logs", "knowledge_retrieval"]

        # Verify evidence types (alert + knowledge + log).
        source_types = {ev["sourceType"] for ev in detail["evidence"]}
        assert {"alert", "knowledge", "log"}.issubset(source_types)

        # Verify report has real non-empty rootCause & remediation & grounded evidenceIds.
        report = detail["report"]
        assert report is not None
        structured = report["structured"]
        assert "Redis 连接池耗尽" in structured["rootCause"]
        assert len(structured["remediation"]) == 2
        assert structured["severity"] == "critical"
        assert structured["confidence"] == 0.93
        assert len(structured["evidenceIds"]) >= 3

        # Verify tool_call_audits recorded both MCP and knowledge tools linked to job_id.
        audits, audit_total = await container.chat_repository.list_tool_audits(
            owner_user_id=_user_a,
            limit=20,
        )
        assert audit_total >= 2
        audited_names = {a.tool_name for a in audits}
        assert {"search_cls_logs", "knowledge_retrieval"}.issubset(audited_names)
        assert all(a.job_id == detail["run"]["jobId"] for a in audits)

        # Verify SSE stream emits full workflow event lifecycle.
        stream_resp = await client.get(f"/aiops/diagnostics/{run_id}:stream", headers=headers_a)
        assert stream_resp.status_code == 200
        sse_types = [evt["event"] for evt in _parse_sse_events(stream_resp.text)]
        assert "workflow.plan" in sse_types
        assert "workflow.step" in sse_types
        assert "workflow.evidence" in sse_types
        assert "workflow.report" in sse_types
        assert "job.complete" in sse_types

        # Verify cross-user isolation on AIOps endpoints.
        assert (
            await client.get(f"/aiops/diagnostics/{run_id}", headers=headers_b)
        ).status_code == 404
        assert (
            await client.get(f"/aiops/diagnostics/{run_id}:stream", headers=headers_b)
        ).status_code == 404
        assert (
            await client.post(
                f"/aiops/diagnostics/{run_id}:save-to-knowledge",
                headers=headers_b,
            )
        ).status_code == 404

        # 6. Promote succeeded diagnosis report into Stage 2 knowledge base as diagnostic-case.
        save_resp = await client.post(
            f"/aiops/diagnostics/{run_id}:save-to-knowledge",
            json={"knowledgeBaseId": kb_id},
            headers=headers_a,
        )
        assert save_resp.status_code == 201, save_resp.text
        saved_data = save_resp.json()["data"]
        saved_doc_id = saved_data["document"]["id"]
        assert saved_data["document"]["knowledgeType"] == "diagnostic-case"
        assert saved_data["report"]["savedDocumentId"] == saved_doc_id
        save_job_id = saved_data["job"]["id"]
        for _ in range(100):
            j = (await client.get(f"/jobs/{save_job_id}", headers=headers_a)).json()["data"]
            if j["status"] == "succeeded":
                break
            await asyncio.sleep(0.05)

        # 7. Subsequent hybrid retrieval finds the promoted diagnostic-case document!
        search_resp = await client.post(
            "/retrieval/search",
            json={
                "query": "checkout-api Redis 连接池耗尽",
                "knowledgeTypes": ["diagnostic-case"],
                "topK": 3,
            },
            headers=headers_a,
        )
        assert search_resp.status_code == 200, search_resp.text
        hits = search_resp.json()["data"]["hits"]
        assert any(hit["documentId"] == saved_doc_id for hit in hits)
    finally:
        await client.aclose()
        await container.shutdown()


async def test_aiops_works_without_cls_mcp_and_without_llm_key_via_deterministic_fallback(
    tmp_path: Path,
) -> None:
    container, client, _chat_model, _mcp_transport, _alerts = await _build_aiops_test_app(
        tmp_path,
        chat_configured=False,
    )
    try:
        _uid, headers = await _register_and_headers(client, "fallback_ops@example.com")
        resp = await client.post(
            "/aiops/diagnostics",
            json={
                "serviceName": "orders-worker",
                "symptoms": "消费队列积压且偶发数据库连接超时",
            },
            headers=headers,
        )
        assert resp.status_code == 202, resp.text
        run_id = resp.json()["data"]["run"]["id"]

        detail = await _wait_for_run_status(client, headers, run_id, {"succeeded"})
        report = detail["report"]
        assert report is not None
        assert report["structured"]["rootCause"]
        assert len(report["structured"]["remediation"]) >= 1
        assert "orders-worker" in report["markdownContent"]
    finally:
        await client.aclose()
        await container.shutdown()
