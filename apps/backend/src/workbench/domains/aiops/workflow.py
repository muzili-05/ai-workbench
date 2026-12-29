"""Real LangGraph Plan-Execute-Replan AIOps diagnosis workflow."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from time import monotonic
from typing import Any, TypedDict, cast
from uuid import uuid4

from workbench.chat.llm import ChatModelProvider, LlmChatError
from workbench.chat.repository import ChatRepository
from workbench.config import AiopsDomainSettings
from workbench.mcp.client import GovernedMcpClient, McpClientError, ResolvedMcpTool
from workbench.mcp.service import McpConnectionService
from workbench.observability import elapsed_ms, redact_text
from workbench.retrieval.service import HybridRetrievalService
from workbench.storage.models import utc_now
from workbench.workflows.engine import get_active_workflow_bridge
from workbench.workflows.repository import WorkflowRunRecord

WORKFLOW_TYPE_AIOPS_DIAGNOSIS = "aiops.diagnosis"
TOOL_KNOWLEDGE_RETRIEVAL = "knowledge_retrieval"
VALID_SEVERITIES = frozenset({"critical", "high", "medium", "low", "info"})
_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


class AiopsWorkflowState(TypedDict):
    """Pure msgpack/JSON-serializable LangGraph state (zero live handles or sockets)."""

    run_id: str
    owner_user_id: str
    title: str
    service_name: str
    symptoms: str
    alert: dict[str, Any]
    available_tools: list[dict[str, Any]]
    plan: list[dict[str, Any]]
    step_cursor: int
    replan_round: int
    executed_steps: list[dict[str, Any]]
    evidence_items: list[dict[str, Any]]
    next_action: str
    report: dict[str, Any]


class AiopsDiagnosisWorkflow:
    """Pluggable AIOps Plan-Execute-Replan workflow compiled on LangGraph + AsyncSqliteSaver."""

    def __init__(
        self,
        *,
        chat_model: ChatModelProvider,
        retrieval_service: HybridRetrievalService,
        mcp_service: McpConnectionService,
        mcp_client: GovernedMcpClient,
        chat_repository: ChatRepository,
        settings: AiopsDomainSettings,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._chat_model = chat_model
        self._retrieval_service = retrieval_service
        self._mcp_service = mcp_service
        self._mcp_client = mcp_client
        self._chat_repo = chat_repository
        self._settings = settings
        self._clock = clock

    @property
    def workflow_type(self) -> str:
        return WORKFLOW_TYPE_AIOPS_DIAGNOSIS

    @property
    def domain_id(self) -> str:
        return "aiops"

    def build_initial_state(self, run: WorkflowRunRecord) -> dict[str, Any]:
        payload = run.input
        raw_alert = payload.get("alert")
        alert = dict(cast(Mapping[str, Any], raw_alert)) if isinstance(raw_alert, Mapping) else {}
        service_name = str(payload.get("serviceName") or alert.get("service") or "").strip()
        symptoms = str(payload.get("symptoms") or alert.get("summary") or "").strip()
        return {
            "run_id": run.id,
            "owner_user_id": run.owner_user_id,
            "title": run.title,
            "service_name": service_name,
            "symptoms": symptoms,
            "alert": alert,
            "available_tools": [],
            "plan": [],
            "step_cursor": 0,
            "replan_round": 0,
            "executed_steps": [],
            "evidence_items": [],
            "next_action": "execute",
            "report": {},
        }

    def extract_output(self, final_state: Mapping[str, Any]) -> dict[str, Any]:
        raw_report = final_state.get("report")
        report = (
            dict(cast(Mapping[str, Any], raw_report)) if isinstance(raw_report, Mapping) else {}
        )
        executed = final_state.get("executed_steps")
        evidence = final_state.get("evidence_items")
        return {
            "report": report,
            "executedStepCount": (
                len(cast(list[Any], executed)) if isinstance(executed, list) else 0
            ),
            "evidenceCount": (
                len(cast(list[Any], evidence)) if isinstance(evidence, list) else 0
            ),
            "replanRounds": int(final_state.get("replan_round") or 0),
        }

    def build_graph(self, checkpointer: Any) -> Any:
        from langgraph.graph import END, START, StateGraph  # type: ignore[import-untyped]

        builder: Any = StateGraph(AiopsWorkflowState)
        builder.add_node("planner", self._planner_node)
        builder.add_node("executor", self._executor_node)
        builder.add_node("replanner", self._replanner_node)
        builder.add_node("reporter", self._reporter_node)

        builder.add_edge(START, "planner")
        builder.add_conditional_edges(
            "planner",
            _route_after_planner,
            {"executor": "executor", "reporter": "reporter"},
        )
        builder.add_edge("executor", "replanner")
        builder.add_conditional_edges(
            "replanner",
            _route_after_replanner,
            {"executor": "executor", "reporter": "reporter"},
        )
        builder.add_edge("reporter", END)
        return builder.compile(checkpointer=checkpointer)

    async def _planner_node(self, state: AiopsWorkflowState) -> dict[str, Any]:
        bridge = get_active_workflow_bridge()
        await bridge.raise_if_cancelled()
        started = monotonic()
        step_id = f"step_{state['run_id']}_planner"
        await bridge.record_step(
            step_id=step_id,
            step_index=0,
            node_name="planner",
            title="检索历史知识并生成诊断计划",
            status="running",
            input_payload={
                "serviceName": state["service_name"],
                "symptoms": state["symptoms"][:300],
            },
        )

        evidence_items: list[dict[str, Any]] = list(state["evidence_items"])

        # 1. Record initial alert or symptom context as deterministic evidence.
        if state["alert"]:
            alert_name = str(state["alert"].get("name") or state["title"])
            alert_summary = str(state["alert"].get("summary") or state["symptoms"] or alert_name)
            ev = await bridge.record_evidence(
                evidence_id=f"ev_{state['run_id']}_alert",
                step_id=step_id,
                source_type="alert",
                title=f"触发告警: {alert_name}",
                summary=redact_text(alert_summary)[:500],
                payload=state["alert"],
            )
            evidence_items.append(_evidence_brief(ev.id, ev.source_type, ev.title, ev.summary))
        elif state["symptoms"]:
            ev = await bridge.record_evidence(
                evidence_id=f"ev_{state['run_id']}_symptom",
                step_id=step_id,
                source_type="symptom",
                title=f"故障现象: {state['title']}",
                summary=redact_text(state["symptoms"])[:500],
                payload={"serviceName": state["service_name"], "symptoms": state["symptoms"]},
            )
            evidence_items.append(_evidence_brief(ev.id, ev.source_type, ev.title, ev.summary))

        # 2. Retrieve real SOPs & historical cases from Stage 2 Hybrid RAG (never fabricate hits).
        seed_query = _build_initial_query(state)
        if seed_query:
            try:
                retrieval = await self._retrieval_service.search(
                    owner_user_id=state["owner_user_id"],
                    query=seed_query,
                    knowledge_types=["sop", "diagnostic-case"],
                    top_k=4,
                    mode="hybrid",
                    use_rerank=True,
                )
                for idx, hit in enumerate(retrieval.hits[:3]):
                    ev = await bridge.record_evidence(
                        evidence_id=f"ev_{state['run_id']}_kb_seed_{idx}",
                        step_id=step_id,
                        source_type="knowledge",
                        title=f"知识库匹配 ({hit.knowledge_type}): {hit.filename}",
                        summary=redact_text(hit.excerpt)[:500],
                        payload={
                            "documentId": hit.document_id,
                            "chunkId": hit.chunk_id,
                            "knowledgeType": hit.knowledge_type,
                            "score": hit.score,
                            "headingPath": hit.heading_path,
                        },
                    )
                    evidence_items.append(
                        _evidence_brief(ev.id, ev.source_type, ev.title, ev.summary)
                    )
            except Exception as exc:
                ev = await bridge.record_evidence(
                    evidence_id=f"ev_{state['run_id']}_kb_warn",
                    step_id=step_id,
                    source_type="system_warning",
                    title="初始 SOP 检索降级",
                    summary=redact_text(str(exc))[:300],
                    payload={},
                )
                evidence_items.append(_evidence_brief(ev.id, ev.source_type, ev.title, ev.summary))

        # 3. Discover user-enabled MCP tools (CLS MCP is 100% optional!).
        discovery = await self._mcp_service.discover_enabled_tools(
            owner_user_id=state["owner_user_id"],
            reserved_names=(TOOL_KNOWLEDGE_RETRIEVAL,),
        )
        available_tools: list[dict[str, Any]] = [
            {
                "name": TOOL_KNOWLEDGE_RETRIEVAL,
                "kind": "builtin",
                "serverName": "knowledge",
                "description": "检索用户知识库中的 SOP、排障案例和技术文档（参数: query, topK）",
            }
        ]
        for tool in discovery.tools:
            available_tools.append(
                {
                    "name": tool.exposed_name,
                    "kind": "mcp",
                    "serverName": tool.server.name,
                    "description": tool.description[:240],
                }
            )

        for idx, warning in enumerate(discovery.warnings):
            ev = await bridge.record_evidence(
                evidence_id=f"ev_{state['run_id']}_mcp_warn_{idx}",
                step_id=step_id,
                source_type="system_warning",
                title="MCP 工具发现告警",
                summary=redact_text(warning)[:400],
                payload={"warning": warning},
            )
            evidence_items.append(_evidence_brief(ev.id, ev.source_type, ev.title, ev.summary))

        # 4. Ask LLM for structured diagnosis plan, falling back deterministically if unavailable.
        allowed_tool_names = {str(item["name"]) for item in available_tools}
        plan = await self._generate_plan(
            state=state,
            available_tools=available_tools,
            evidence_items=evidence_items,
            allowed_tool_names=allowed_tool_names,
        )
        await bridge.save_plan(plan)
        await bridge.record_step(
            step_id=step_id,
            step_index=0,
            node_name="planner",
            title="检索历史知识并生成诊断计划",
            status="succeeded",
            output_payload={
                "plannedSteps": len(plan),
                "availableTools": [t["name"] for t in available_tools],
            },
            latency_ms=int(elapsed_ms(started)),
            finished=True,
        )
        return {
            "available_tools": available_tools,
            "plan": plan,
            "step_cursor": 0,
            "evidence_items": evidence_items,
            "next_action": "execute" if plan else "report",
        }

    async def _executor_node(self, state: AiopsWorkflowState) -> dict[str, Any]:
        bridge = get_active_workflow_bridge()
        await bridge.raise_if_cancelled()

        plan = [dict(item) for item in state["plan"]]
        cursor = state["step_cursor"]
        if cursor >= len(plan):
            return {"next_action": "report"}

        current = dict(plan[cursor])
        step_id = str(current.get("stepId") or f"step_{state['run_id']}_exec_{cursor + 1}")
        tool_name = str(current.get("toolName") or TOOL_KNOWLEDGE_RETRIEVAL)
        step_title = str(current.get("title") or f"执行诊断步骤 {cursor + 1}")
        raw_args = current.get("arguments")
        arguments: dict[str, Any] = (
            dict(cast(Mapping[str, Any], raw_args)) if isinstance(raw_args, Mapping) else {}
        )

        started = monotonic()
        step_index = len(state["executed_steps"]) + 1
        await bridge.record_step(
            step_id=step_id,
            step_index=step_index,
            node_name="executor",
            title=step_title,
            status="running",
            tool_name=tool_name,
            input_payload=arguments,
        )

        evidence_items = list(state["evidence_items"])
        executed_steps = list(state["executed_steps"])
        step_status = "succeeded"
        output_summary = ""
        error_text: str | None = None

        if tool_name == TOOL_KNOWLEDGE_RETRIEVAL:
            step_status, output_summary, error_text, new_evidence = await self._run_knowledge_step(
                owner_user_id=state["owner_user_id"],
                step_id=step_id,
                arguments=arguments,
                fallback_query=_build_initial_query(state),
            )
            evidence_items.extend(new_evidence)
        else:
            step_status, output_summary, error_text, new_evidence = await self._run_mcp_step(
                owner_user_id=state["owner_user_id"],
                step_id=step_id,
                tool_name=tool_name,
                arguments=arguments,
            )
            evidence_items.extend(new_evidence)

        latency = int(elapsed_ms(started))
        current["status"] = step_status
        plan[cursor] = current
        await bridge.save_plan(plan)

        await bridge.record_step(
            step_id=step_id,
            step_index=step_index,
            node_name="executor",
            title=step_title,
            status=step_status,
            tool_name=tool_name,
            input_payload=arguments,
            output_payload={"summary": output_summary[:1000], "error": error_text},
            latency_ms=latency,
            finished=True,
        )

        executed_steps.append(
            {
                "stepId": step_id,
                "title": step_title,
                "toolName": tool_name,
                "status": step_status,
                "summary": output_summary[:400],
            }
        )
        return {
            "plan": plan,
            "step_cursor": cursor + 1,
            "executed_steps": executed_steps,
            "evidence_items": evidence_items,
        }

    async def _replanner_node(self, state: AiopsWorkflowState) -> dict[str, Any]:
        bridge = get_active_workflow_bridge()
        await bridge.raise_if_cancelled()

        executed_count = len(state["executed_steps"])
        cursor = state["step_cursor"]
        plan = [dict(item) for item in state["plan"]]
        replan_round = state["replan_round"]

        remaining_budget = self._settings.max_plan_steps - executed_count
        if remaining_budget <= 0:
            return {"next_action": "report"}

        if replan_round >= self._settings.max_replan_rounds or not self._chat_model.is_configured:
            return {"next_action": "execute" if cursor < len(plan) else "report"}

        started = monotonic()
        step_id = f"step_{state['run_id']}_replan_{replan_round + 1}"
        allowed_tool_names = {str(item["name"]) for item in state["available_tools"]}
        decision = await self._ask_replanner_llm(
            state=state,
            remaining_budget=remaining_budget,
            allowed_tool_names=allowed_tool_names,
        )

        if decision is None:
            return {
                "replan_round": replan_round + 1,
                "next_action": "execute" if cursor < len(plan) else "report",
            }

        action = decision["action"]
        reason = decision["reason"]
        next_action = "report"
        updated_plan = plan

        if action == "replan":
            raw_new_steps = decision["steps"]
            normalized = _normalize_plan_steps(
                raw_new_steps,
                run_id=state["run_id"],
                start_index=cursor,
                max_steps=remaining_budget,
                allowed_tool_names=allowed_tool_names,
            )
            if normalized:
                updated_plan = plan[:cursor] + normalized
                await bridge.save_plan(updated_plan)
                next_action = "execute"
            else:
                next_action = "execute" if cursor < len(plan) else "report"
        elif action == "continue":
            next_action = "execute" if cursor < len(plan) else "report"
        else:
            next_action = "report"

        await bridge.record_step(
            step_id=step_id,
            step_index=executed_count + 100 + replan_round,
            node_name="replanner",
            title=f"动态重规划决策 (第 {replan_round + 1} 轮)",
            status="succeeded",
            input_payload={"cursor": cursor, "executedCount": executed_count},
            output_payload={
                "action": action,
                "nextAction": next_action,
                "reason": reason[:400],
                "totalPlannedSteps": len(updated_plan),
            },
            latency_ms=int(elapsed_ms(started)),
            finished=True,
        )
        return {
            "plan": updated_plan,
            "replan_round": replan_round + 1,
            "next_action": next_action,
        }

    async def _reporter_node(self, state: AiopsWorkflowState) -> dict[str, Any]:
        bridge = get_active_workflow_bridge()
        await bridge.raise_if_cancelled()
        started = monotonic()
        step_id = f"step_{state['run_id']}_reporter"

        structured, markdown_report = await self._generate_report(state)
        await bridge.save_report(
            title=f"{state['title']} - 诊断报告",
            markdown_content=markdown_report,
            structured=structured,
        )
        await bridge.record_step(
            step_id=step_id,
            step_index=999,
            node_name="reporter",
            title="生成结构化根因与处置报告",
            status="succeeded",
            output_payload={
                "severity": structured["severity"],
                "confidence": structured["confidence"],
                "evidenceCount": len(structured["evidenceIds"]),
            },
            latency_ms=int(elapsed_ms(started)),
            finished=True,
        )
        return {"report": structured, "next_action": "report"}

    async def _run_knowledge_step(
        self,
        *,
        owner_user_id: str,
        step_id: str,
        arguments: Mapping[str, Any],
        fallback_query: str,
    ) -> tuple[str, str, str | None, list[dict[str, Any]]]:
        bridge = get_active_workflow_bridge()
        query = str(arguments.get("query") or fallback_query).strip() or "故障排查"
        raw_top_k = arguments.get("topK", 4)
        top_k = raw_top_k if isinstance(raw_top_k, int) and 1 <= raw_top_k <= 10 else 4
        audit_id = f"aud_{uuid4().hex}"
        started = monotonic()
        args_summary = redact_text(
            json.dumps({"query": query, "topK": top_k}, ensure_ascii=False)
        )[:500]
        await self._chat_repo.start_tool_audit(
            audit_id=audit_id,
            owner_user_id=owner_user_id,
            session_id=None,
            job_id=bridge.job_context.job.id,
            tool_name=TOOL_KNOWLEDGE_RETRIEVAL,
            server_name="knowledge",
            arguments_summary=args_summary,
            now=self._clock(),
        )
        new_evidence: list[dict[str, Any]] = []
        try:
            result = await self._retrieval_service.search(
                owner_user_id=owner_user_id,
                query=query,
                top_k=top_k,
                mode="hybrid",
                use_rerank=True,
            )
            if result.hits:
                summaries: list[str] = []
                for idx, hit in enumerate(result.hits[:top_k]):
                    ev = await bridge.record_evidence(
                        evidence_id=f"ev_{step_id}_kb_{idx}",
                        step_id=step_id,
                        source_type="knowledge",
                        title=f"知识检索命中: {hit.filename}",
                        summary=redact_text(hit.excerpt)[:500],
                        payload={
                            "documentId": hit.document_id,
                            "chunkId": hit.chunk_id,
                            "knowledgeType": hit.knowledge_type,
                            "score": hit.score,
                        },
                    )
                    new_evidence.append(
                        _evidence_brief(
                            ev.id,
                            ev.source_type,
                            ev.title,
                            ev.summary,
                            knowledge_type=hit.knowledge_type,
                            is_hit=True,
                        )
                    )
                    summaries.append(f"[{hit.filename}] {hit.excerpt[:140]}")
                output_summary = f"命中 {len(result.hits)} 条知识片段: " + " | ".join(summaries[:2])
            else:
                output_summary = "知识库未命中相关记录，未伪造引用。"
                ev = await bridge.record_evidence(
                    evidence_id=f"ev_{step_id}_kb_empty",
                    step_id=step_id,
                    source_type="knowledge",
                    title="知识检索无命中",
                    summary=f"查询 '{query[:80]}' 在知识库中无匹配文档。",
                    payload={"query": query, "hitCount": 0},
                )
                new_evidence.append(
                    _evidence_brief(ev.id, ev.source_type, ev.title, ev.summary, is_hit=False)
                )

            await self._chat_repo.finish_tool_audit(
                audit_id=audit_id,
                status="succeeded",
                result_summary=redact_text(output_summary)[:500],
                error_summary=None,
                latency_ms=int(elapsed_ms(started)),
                now=self._clock(),
            )
            return "succeeded", output_summary, None, new_evidence
        except Exception as exc:
            err = redact_text(str(exc))[:400]
            await self._chat_repo.finish_tool_audit(
                audit_id=audit_id,
                status="failed",
                result_summary=None,
                error_summary=err,
                latency_ms=int(elapsed_ms(started)),
                now=self._clock(),
            )
            ev = await bridge.record_evidence(
                evidence_id=f"ev_{step_id}_err",
                step_id=step_id,
                source_type="tool_error",
                title="知识检索工具执行失败",
                summary=err,
                payload={"toolName": TOOL_KNOWLEDGE_RETRIEVAL},
            )
            new_evidence.append(_evidence_brief(ev.id, ev.source_type, ev.title, ev.summary))
            return "failed", f"知识检索失败: {err}", err, new_evidence

    async def _run_mcp_step(
        self,
        *,
        owner_user_id: str,
        step_id: str,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> tuple[str, str, str | None, list[dict[str, Any]]]:
        bridge = get_active_workflow_bridge()
        discovery = await self._mcp_service.discover_enabled_tools(
            owner_user_id=owner_user_id,
            reserved_names=(TOOL_KNOWLEDGE_RETRIEVAL,),
        )
        resolved: ResolvedMcpTool | None = next(
            (item for item in discovery.tools if item.exposed_name == tool_name),
            None,
        )
        audit_id = f"aud_{uuid4().hex}"
        started = monotonic()
        server_name = resolved.server.name if resolved is not None else "unknown"
        await self._chat_repo.start_tool_audit(
            audit_id=audit_id,
            owner_user_id=owner_user_id,
            session_id=None,
            job_id=bridge.job_context.job.id,
            tool_name=tool_name,
            server_name=server_name,
            arguments_summary=redact_text(json.dumps(dict(arguments), ensure_ascii=False))[:500],
            now=self._clock(),
        )
        new_evidence: list[dict[str, Any]] = []
        if resolved is None:
            err = f"MCP tool '{tool_name}' is not available or disabled."
            await self._chat_repo.finish_tool_audit(
                audit_id=audit_id,
                status="failed",
                result_summary=None,
                error_summary=err,
                latency_ms=int(elapsed_ms(started)),
                now=self._clock(),
            )
            ev = await bridge.record_evidence(
                evidence_id=f"ev_{step_id}_missing",
                step_id=step_id,
                source_type="tool_error",
                title=f"MCP 工具不可用: {tool_name}",
                summary=err,
                payload={"toolName": tool_name},
            )
            new_evidence.append(_evidence_brief(ev.id, ev.source_type, ev.title, ev.summary))
            return "failed", err, err, new_evidence

        try:
            raw_output = await self._mcp_client.call_tool(resolved, arguments)
            redacted = redact_text(raw_output)
            await self._chat_repo.finish_tool_audit(
                audit_id=audit_id,
                status="succeeded",
                result_summary=redacted[:500],
                error_summary=None,
                latency_ms=int(elapsed_ms(started)),
                now=self._clock(),
            )
            source_type = _classify_mcp_evidence_type(resolved)
            ev = await bridge.record_evidence(
                evidence_id=f"ev_{step_id}_mcp",
                step_id=step_id,
                source_type=source_type,
                title=f"工具证据 ({resolved.server.name}/{resolved.original_name})",
                summary=redacted[:500],
                payload={
                    "toolName": tool_name,
                    "serverName": resolved.server.name,
                    "arguments": dict(arguments),
                    "rawPreview": redacted[:2000],
                },
            )
            new_evidence.append(_evidence_brief(ev.id, ev.source_type, ev.title, ev.summary))
            return "succeeded", redacted[:800], None, new_evidence
        except (McpClientError, Exception) as exc:
            err = redact_text(str(exc))[:400]
            await self._chat_repo.finish_tool_audit(
                audit_id=audit_id,
                status="failed",
                result_summary=None,
                error_summary=err,
                latency_ms=int(elapsed_ms(started)),
                now=self._clock(),
            )
            ev = await bridge.record_evidence(
                evidence_id=f"ev_{step_id}_mcp_err",
                step_id=step_id,
                source_type="tool_error",
                title=f"MCP 工具失败: {tool_name}",
                summary=err,
                payload={"toolName": tool_name, "serverName": resolved.server.name},
            )
            new_evidence.append(_evidence_brief(ev.id, ev.source_type, ev.title, ev.summary))
            return "failed", f"工具调用失败: {err}", err, new_evidence

    async def _generate_plan(
        self,
        *,
        state: AiopsWorkflowState,
        available_tools: Sequence[Mapping[str, Any]],
        evidence_items: Sequence[Mapping[str, Any]],
        allowed_tool_names: set[str],
    ) -> list[dict[str, Any]]:
        if self._chat_model.is_configured:
            prompt_payload = {
                "title": state["title"],
                "serviceName": state["service_name"],
                "symptoms": state["symptoms"],
                "alert": state["alert"],
                "initialEvidence": list(evidence_items)[:5],
                "availableTools": list(available_tools),
                "maxSteps": self._settings.max_plan_steps,
            }
            messages = [
                {
                    "role": "system",
                    "content": (
                        "你是 AIOps 诊断规划器。根据故障上下文和可用工具输出严格 JSON："
                        '{"steps":[{"title":"...","toolName":"...","arguments":{},"rationale":"..."}]}'
                        "。只能选择 availableTools 中的 toolName，不得虚构工具。"
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(prompt_payload, ensure_ascii=False),
                },
            ]
            try:
                raw = await self._chat_model.complete_text(messages=messages, use_fast_model=True)
                parsed = _parse_json_object(raw)
                if parsed is not None and isinstance(parsed.get("steps"), list):
                    normalized = _normalize_plan_steps(
                        cast(list[Any], parsed["steps"]),
                        run_id=state["run_id"],
                        start_index=0,
                        max_steps=self._settings.max_plan_steps,
                        allowed_tool_names=allowed_tool_names,
                    )
                    if normalized:
                        return normalized
            except LlmChatError:
                pass

        # Deterministic read-only fallback plan: NEVER blindly invoke arbitrary user MCP tools
        # that may have side effects; rely strictly on read-only knowledge retrieval.
        fallback_raw: list[dict[str, Any]] = [
            {
                "title": "检索相关故障案例与排障手册",
                "toolName": TOOL_KNOWLEDGE_RETRIEVAL,
                "arguments": {"query": _build_initial_query(state), "topK": 4},
                "rationale": "关联历史根因与处置 SOP",
            }
        ]
        return _normalize_plan_steps(
            fallback_raw,
            run_id=state["run_id"],
            start_index=0,
            max_steps=self._settings.max_plan_steps,
            allowed_tool_names=allowed_tool_names,
        )

    async def _ask_replanner_llm(
        self,
        *,
        state: AiopsWorkflowState,
        remaining_budget: int,
        allowed_tool_names: set[str],
    ) -> dict[str, Any] | None:
        context_payload = {
            "title": state["title"],
            "serviceName": state["service_name"],
            "symptoms": state["symptoms"],
            "executedSteps": state["executed_steps"],
            "remainingPlannedSteps": state["plan"][state["step_cursor"] :],
            "collectedEvidence": state["evidence_items"][-10:],
            "availableTools": state["available_tools"],
            "remainingStepBudget": remaining_budget,
        }
        messages = [
            {
                "role": "system",
                "content": (
                    "你是 AIOps 动态重规划器。基于已收集证据决定下一步动作，返回严格 JSON："
                    '{"action":"continue|replan|report","reason":"...","additionalSteps":[...]}'
                    "。证据充分时返回 report；需要追加或改写排查步骤时返回 replan 并给出 "
                    "additionalSteps（每步含 title, toolName, arguments, rationale）；"
                    "按原计划继续则返回 continue。"
                ),
            },
            {
                "role": "user",
                "content": json.dumps(context_payload, ensure_ascii=False),
            },
        ]
        try:
            raw = await self._chat_model.complete_text(messages=messages, use_fast_model=True)
        except LlmChatError:
            return None

        parsed = _parse_json_object(raw)
        if parsed is None:
            return None
        action = str(parsed.get("action") or "").strip().lower()
        if action not in {"continue", "replan", "report"}:
            return None
        raw_steps = parsed.get("additionalSteps")
        if not isinstance(raw_steps, list):
            raw_steps = parsed.get("steps")
        steps_list = cast(list[Any], raw_steps) if isinstance(raw_steps, list) else []
        return {
            "action": action,
            "reason": str(parsed.get("reason") or ""),
            "steps": steps_list,
            "allowedToolNames": sorted(allowed_tool_names),
        }

    async def _generate_report(self, state: AiopsWorkflowState) -> tuple[dict[str, Any], str]:
        valid_evidence_ids = [str(item["evidenceId"]) for item in state["evidence_items"]]
        valid_id_set = set(valid_evidence_ids)
        default_severity = _infer_default_severity(state["alert"])

        parsed: dict[str, Any] | None = None
        if self._chat_model.is_configured:
            payload = {
                "title": state["title"],
                "serviceName": state["service_name"],
                "symptoms": state["symptoms"],
                "alert": state["alert"],
                "executedSteps": state["executed_steps"],
                "evidence": state["evidence_items"],
            }
            messages = [
                {
                    "role": "system",
                    "content": (
                        "你是 AIOps 诊断报告生成器。必须严格基于 evidence 输出结构化 JSON："
                        '{"rootCause":"...","remediation":["步骤1","步骤2"],'
                        '"severity":"critical|high|medium|low|info","confidence":0.85,'
                        '"summary":"...","evidenceIds":["ev_..."],"markdownReport":"# ..."}'
                        "。不得编造未出现在 evidence 中的日志或数据。"
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(payload, ensure_ascii=False),
                },
            ]
            try:
                raw = await self._chat_model.complete_text(messages=messages, use_fast_model=False)
                parsed = _parse_json_object(raw)
            except LlmChatError:
                parsed = None

        root_cause = ""
        remediation: list[str] = []
        severity = default_severity
        confidence = 0.65 if valid_evidence_ids else 0.35
        summary = ""
        cited_ids: list[str] = []
        markdown_report = ""

        if parsed is not None:
            raw_root = parsed.get("rootCause")
            if isinstance(raw_root, str) and raw_root.strip():
                root_cause = raw_root.strip()
            raw_rem = parsed.get("remediation")
            if isinstance(raw_rem, list):
                remediation = [
                    str(item).strip()
                    for item in cast(list[Any], raw_rem)
                    if str(item).strip()
                ]
            elif isinstance(raw_rem, str) and raw_rem.strip():
                remediation = [raw_rem.strip()]
            raw_sev = str(parsed.get("severity") or "").strip().lower()
            if raw_sev in VALID_SEVERITIES:
                severity = raw_sev
            raw_conf = parsed.get("confidence")
            if isinstance(raw_conf, (int, float)) and not isinstance(raw_conf, bool):
                confidence = max(0.0, min(1.0, float(raw_conf)))
            raw_sum = parsed.get("summary")
            if isinstance(raw_sum, str) and raw_sum.strip():
                summary = raw_sum.strip()
            raw_ids = parsed.get("evidenceIds")
            if isinstance(raw_ids, list):
                cited_ids = [
                    str(ev_id)
                    for ev_id in cast(list[Any], raw_ids)
                    if str(ev_id) in valid_id_set
                ]
            raw_md = parsed.get("markdownReport")
            if isinstance(raw_md, str) and raw_md.strip():
                markdown_report = raw_md.strip()

        if not cited_ids:
            cited_ids = valid_evidence_ids

        if not root_cause:
            root_cause = _build_fallback_root_cause(state)
        if not remediation:
            remediation = _build_fallback_remediation(state)
        if not summary:
            summary = (
                f"围绕「{state['title']}」完成 {len(state['executed_steps'])} 步排查，"
                f"采集 {len(valid_evidence_ids)} 条证据。"
            )

        structured: dict[str, Any] = {
            "rootCause": root_cause,
            "remediation": remediation,
            "severity": severity,
            "confidence": round(confidence, 3),
            "summary": summary,
            "evidenceIds": cited_ids,
        }
        if not markdown_report:
            markdown_report = _render_markdown_report(state=state, structured=structured)
        return structured, markdown_report


def _route_after_planner(state: AiopsWorkflowState) -> str:
    if state["plan"] and state["step_cursor"] < len(state["plan"]):
        return "executor"
    return "reporter"


def _route_after_replanner(state: AiopsWorkflowState) -> str:
    if state["next_action"] == "execute" and state["step_cursor"] < len(state["plan"]):
        return "executor"
    return "reporter"


def _evidence_brief(
    evidence_id: str,
    source_type: str,
    title: str,
    summary: str,
    *,
    knowledge_type: str | None = None,
    is_hit: bool | None = None,
) -> dict[str, Any]:
    brief: dict[str, Any] = {
        "evidenceId": evidence_id,
        "sourceType": source_type,
        "title": title,
        "summary": summary[:400],
    }
    if knowledge_type is not None:
        brief["knowledgeType"] = knowledge_type
    if is_hit is not None:
        brief["isHit"] = is_hit
    return brief


def _build_initial_query(state: AiopsWorkflowState) -> str:
    parts: list[str] = []
    if state["service_name"]:
        parts.append(state["service_name"])
    alert_name = str(state["alert"].get("name") or "").strip()
    if alert_name:
        parts.append(alert_name)
    if state["symptoms"]:
        parts.append(state["symptoms"][:160])
    if not parts and state["title"]:
        parts.append(state["title"])
    return " ".join(parts).strip()


def _normalize_plan_steps(
    raw_steps: Sequence[Any],
    *,
    run_id: str,
    start_index: int,
    max_steps: int,
    allowed_tool_names: set[str],
) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for offset, raw in enumerate(raw_steps):
        if len(normalized) >= max_steps:
            break
        if not isinstance(raw, Mapping):
            continue
        item = cast(Mapping[str, Any], raw)
        tool_name = str(item.get("toolName") or "").strip()
        if tool_name not in allowed_tool_names:
            continue
        title = str(item.get("title") or f"调用 {tool_name}").strip()[:160]
        raw_args = item.get("arguments")
        args = dict(cast(Mapping[str, Any], raw_args)) if isinstance(raw_args, Mapping) else {}
        rationale = str(item.get("rationale") or "").strip()[:300]
        seq = start_index + offset + 1
        normalized.append(
            {
                "stepId": f"step_{run_id}_exec_{seq}_{uuid4().hex[:6]}",
                "title": title,
                "toolName": tool_name,
                "arguments": args,
                "rationale": rationale,
                "status": "pending",
            }
        )
    return normalized


def _parse_json_object(text: str) -> dict[str, Any] | None:
    stripped = text.strip()
    if not stripped:
        return None
    match = _JSON_BLOCK_RE.search(stripped)
    candidate = match.group(1) if match is not None else stripped
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        loaded: Any = json.loads(candidate[start : end + 1])
    except json.JSONDecodeError:
        return None
    return cast(dict[str, Any], loaded) if isinstance(loaded, dict) else None


def _classify_mcp_evidence_type(tool: ResolvedMcpTool) -> str:
    combined = f"{tool.server.name} {tool.original_name}".lower()
    if any(token in combined for token in ("cls", "log", "trace", "loki")):
        return "log"
    if any(token in combined for token in ("prom", "metric", "alert")):
        return "metric"
    return "mcp_tool"


def _infer_default_severity(alert: Mapping[str, Any]) -> str:
    raw = str(alert.get("severity") or "").strip().lower()
    if raw in VALID_SEVERITIES:
        return raw
    if raw in {"warning", "p1"}:
        return "high"
    if raw == "p0":
        return "critical"
    return "medium"


def _build_fallback_root_cause(state: AiopsWorkflowState) -> str:
    svc = state["service_name"] or "目标服务"
    highlights = [
        f"{item['title']}: {item['summary'][:120]}"
        for item in state["evidence_items"]
        if item.get("sourceType") in {"log", "mcp_tool", "knowledge", "alert"}
    ]
    if highlights:
        return f"基于已采集证据，{svc} 异常与以下观测直接相关：{'；'.join(highlights[:2])}。"
    return (
        f"已完成对 {svc} 的初步排查，当前尚缺少足够实时日志或指标证据以唯一锁定根因，"
        "建议补充观测源后复查。"
    )


def _build_fallback_remediation(state: AiopsWorkflowState) -> list[str]:
    svc = state["service_name"] or "目标服务"
    steps: list[str] = []
    kb_hits = [
        item
        for item in state["evidence_items"]
        if item.get("sourceType") == "knowledge" and item.get("isHit") is True
    ]
    if kb_hits:
        top = kb_hits[0]
        ktype = str(top.get("knowledgeType") or "").strip().lower()
        if ktype == "sop":
            kind_label = "SOP 手册"
        elif ktype == "diagnostic-case":
            kind_label = "历史诊断案例"
        else:
            kind_label = "知识文档"
        snippet = " ".join(str(top.get("summary") or "").split())[:140]
        steps.append(f"优先对照已命中{kind_label}「{top['title']}」执行核查与处置：{snippet}")
    steps.append(f"核查 {svc} 最近变更、资源水位（CPU/内存/连接池/队列积压）及上游依赖错误率。")
    steps.append("完成隔离、扩容或死信重放后，持续观测 Prometheus 对应告警指标回落并沉淀案例。")
    return steps


def _render_markdown_report(
    *,
    state: AiopsWorkflowState,
    structured: Mapping[str, Any],
) -> str:
    rem_items = cast(list[str], structured.get("remediation") or [])
    rem_lines = "\n".join(f"{idx}. {line}" for idx, line in enumerate(rem_items, start=1))
    ev_lines = "\n".join(
        f"- `{item['evidenceId']}` [{item['sourceType']}] **{item['title']}**: {item['summary']}"
        for item in state["evidence_items"]
    )
    if not ev_lines:
        ev_lines = "- 无额外证据记录。"
    return (
        f"# {state['title']} - 诊断报告\n\n"
        f"- **服务**: {state['service_name'] or '未指定'}\n"
        f"- **严重度**: `{structured['severity']}`\n"
        f"- **置信度**: `{structured['confidence']}`\n\n"
        f"## 摘要\n\n{structured['summary']}\n\n"
        f"## 根因分析\n\n{structured['rootCause']}\n\n"
        f"## 处置与恢复建议\n\n{rem_lines}\n\n"
        f"## 证据链\n\n{ev_lines}\n"
    )
