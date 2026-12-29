"""Declarative DomainProfile for the optional AIOps vertical domain."""

from __future__ import annotations

from workbench.domains.registry import DomainProfile

AIOPS_DOMAIN_PROFILE = DomainProfile(
    domain_id="aiops",
    display_name="AIOps 智能诊断",
    system_policy=(
        "你是 AI Workbench 的 AIOps 智能运维与故障诊断专家。"
        "诊断必须遵循证据优先原则：优先检索历史案例与 SOP，按需调用用户已启用的观测/日志工具，"
        "严禁编造日志内容、告警指标或未实际执行的工具结果。"
        "结论应明确给出根因、严重度、置信度与可执行的恢复建议，默认使用简体中文。"
    ),
    default_knowledge_types=("sop", "diagnostic-case", "document"),
    metadata={
        "optional": "true",
        "workflowType": "aiops.diagnosis",
    },
)
