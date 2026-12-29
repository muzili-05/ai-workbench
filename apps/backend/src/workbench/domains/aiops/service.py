"""Pluggable AIOps domain service coordinating alerts, diagnosis runs, and case promotion."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any, cast

from workbench.config import AiopsDomainSettings
from workbench.documents.service import DocumentIngestionService, DocumentUploadResult
from workbench.domains.aiops.alerts import AlertFetchResult, AlertProvider
from workbench.domains.aiops.workflow import WORKFLOW_TYPE_AIOPS_DIAGNOSIS
from workbench.domains.registry import DomainRegistry
from workbench.errors import AppError
from workbench.jobs.repository import BackgroundJobRecord
from workbench.storage.models import utc_now
from workbench.workflows.engine import WorkflowEngine, WorkflowRunDetail
from workbench.workflows.repository import (
    WorkflowReportRecord,
    WorkflowRepository,
    WorkflowRunRecord,
)


class AiopsService:
    """High-level application service for the optional AIOps vertical domain."""

    def __init__(
        self,
        *,
        workflow_engine: WorkflowEngine,
        workflow_repository: WorkflowRepository,
        alert_provider: AlertProvider,
        document_service: DocumentIngestionService,
        domain_registry: DomainRegistry,
        settings: AiopsDomainSettings,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._engine = workflow_engine
        self._repo = workflow_repository
        self._alert_provider = alert_provider
        self._document_service = document_service
        self._domain_registry = domain_registry
        self._settings = settings
        self._clock = clock

    @property
    def is_enabled(self) -> bool:
        return self._domain_registry.is_enabled("aiops") and self._engine.is_registered(
            WORKFLOW_TYPE_AIOPS_DIAGNOSIS
        )

    def _ensure_enabled(self) -> None:
        if not self.is_enabled:
            raise AppError(
                "SYSTEM_UNAVAILABLE",
                "AIOps domain is disabled. Enable domains.aiops.enabled in project config.",
            )

    async def list_active_alerts(self) -> AlertFetchResult:
        self._ensure_enabled()
        return await self._alert_provider.fetch_active_alerts()

    async def start_diagnosis(
        self,
        *,
        owner_user_id: str,
        title: str | None = None,
        alert: Mapping[str, Any] | None = None,
        symptoms: str | None = None,
        service_name: str | None = None,
    ) -> tuple[WorkflowRunRecord, BackgroundJobRecord]:
        self._ensure_enabled()
        alert_dict = dict(alert) if alert is not None else {}
        clean_symptoms = (symptoms or "").strip()
        clean_service = (service_name or str(alert_dict.get("service") or "")).strip()
        clean_title = (title or "").strip()

        if not (alert_dict or clean_symptoms or clean_title or clean_service):
            raise AppError(
                "VALIDATION_INVALID_ARGUMENT",
                "At least one of alert, symptoms, serviceName, or title must be provided.",
            )

        if not clean_title:
            alert_name = str(alert_dict.get("name") or "").strip()
            if alert_name and clean_service:
                clean_title = f"[{clean_service}] {alert_name}"
            elif alert_name:
                clean_title = alert_name
            elif clean_service:
                clean_title = f"{clean_service} 故障诊断"
            else:
                clean_title = clean_symptoms[:60]

        input_payload: dict[str, Any] = {
            "serviceName": clean_service,
            "symptoms": clean_symptoms,
            "alert": alert_dict,
        }
        return await self._engine.start_run(
            owner_user_id=owner_user_id,
            workflow_type=WORKFLOW_TYPE_AIOPS_DIAGNOSIS,
            title=clean_title,
            input_payload=input_payload,
            max_attempts=2,
        )

    async def list_diagnoses(
        self,
        *,
        owner_user_id: str,
        status: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[WorkflowRunRecord], int]:
        self._ensure_enabled()
        return await self._engine.list_runs(
            owner_user_id=owner_user_id,
            domain_id="aiops",
            workflow_type=WORKFLOW_TYPE_AIOPS_DIAGNOSIS,
            status=status,
            limit=limit,
            offset=offset,
        )

    async def get_diagnosis_detail(
        self,
        *,
        owner_user_id: str,
        run_id: str,
    ) -> WorkflowRunDetail:
        self._ensure_enabled()
        detail = await self._engine.get_run_detail(owner_user_id=owner_user_id, run_id=run_id)
        if detail.run.domain_id != "aiops":
            raise AppError("RESOURCE_NOT_FOUND", "AIOps diagnosis run not found.")
        return detail

    async def cancel_diagnosis(
        self,
        *,
        owner_user_id: str,
        run_id: str,
    ) -> WorkflowRunRecord:
        self._ensure_enabled()
        run = await self._engine.get_run(owner_user_id=owner_user_id, run_id=run_id)
        if run.domain_id != "aiops":
            raise AppError("RESOURCE_NOT_FOUND", "AIOps diagnosis run not found.")
        return await self._engine.cancel_run(owner_user_id=owner_user_id, run_id=run_id)

    async def save_diagnosis_to_knowledge(
        self,
        *,
        owner_user_id: str,
        run_id: str,
        knowledge_base_id: str | None = None,
    ) -> tuple[WorkflowReportRecord, DocumentUploadResult]:
        self._ensure_enabled()
        detail = await self.get_diagnosis_detail(owner_user_id=owner_user_id, run_id=run_id)
        if detail.run.status != "succeeded" or detail.report is None:
            raise AppError(
                "BUSINESS_CONFLICT",
                "Only succeeded diagnosis runs with a generated report can be saved to knowledge.",
            )

        target_kb_id = await self._resolve_target_kb_id(
            owner_user_id=owner_user_id,
            knowledge_base_id=knowledge_base_id,
        )

        case_filename = f"aiops-case-{detail.run.id}.md"

        # Idempotent promotion & crash recovery: reuse either an already-linked document or a
        # previously uploaded run-scoped case document (in case link_saved_document failed earlier).
        existing_doc = None
        if detail.report.saved_document_id is not None:
            try:
                existing_doc = await self._document_service.get_document(
                    owner_user_id=owner_user_id,
                    kb_id=target_kb_id,
                    doc_id=detail.report.saved_document_id,
                )
            except AppError:
                existing_doc = None

        if existing_doc is None:
            offset = 0
            page_size = 100
            while True:
                kb_docs, total = await self._document_service.list_documents(
                    owner_user_id=owner_user_id,
                    kb_id=target_kb_id,
                    limit=page_size,
                    offset=offset,
                )
                existing_doc = next(
                    (
                        doc
                        for doc in kb_docs
                        if doc.status == "ready"
                        and doc.knowledge_type == "diagnostic-case"
                        and doc.metadata.get("sourceRunId") == detail.run.id
                    ),
                    None,
                )
                if existing_doc is not None:
                    break
                offset += len(kb_docs)
                if not kb_docs or offset >= total:
                    break

        if existing_doc is not None and existing_doc.status == "ready":
            linked = await self._repo.link_saved_document(
                owner_user_id=owner_user_id,
                run_id=detail.run.id,
                document_id=existing_doc.id,
                now=self._clock(),
            )
            job = None
            if existing_doc.index_status not in {"indexed", "indexing"}:
                existing_doc, job = await self._document_service.enqueue_index_document(
                    owner_user_id=owner_user_id,
                    kb_id=target_kb_id,
                    doc_id=existing_doc.id,
                )
            return (linked or detail.report), DocumentUploadResult(
                document=existing_doc,
                duplicate_of_document_id=existing_doc.id,
                overwritten=False,
                job=job,
            )

        markdown_doc = _render_diagnostic_case_markdown(detail)
        upload = await self._document_service.ingest_document(
            owner_user_id=owner_user_id,
            kb_id=target_kb_id,
            filename=case_filename,
            raw_bytes=markdown_doc.encode("utf-8"),
            mime_type="text/markdown",
            overwrite=False,
            auto_index=True,
            knowledge_type="diagnostic-case",
            extra_metadata={
                "sourceRunId": detail.run.id,
                "domain": "aiops",
                "severity": str(detail.report.structured.get("severity") or "medium"),
                "serviceName": str(detail.run.input.get("serviceName") or ""),
            },
        )
        linked = await self._repo.link_saved_document(
            owner_user_id=owner_user_id,
            run_id=detail.run.id,
            document_id=upload.document.id,
            now=self._clock(),
        )
        return (linked or detail.report), upload

    async def _resolve_target_kb_id(
        self,
        *,
        owner_user_id: str,
        knowledge_base_id: str | None,
    ) -> str:
        if knowledge_base_id is not None and knowledge_base_id.strip():
            kb = await self._document_service.get_knowledge_base(
                owner_user_id=owner_user_id,
                kb_id=knowledge_base_id.strip(),
            )
            return kb.id
        kbs = await self._document_service.list_knowledge_bases(owner_user_id=owner_user_id)
        for kb in kbs:
            if kb.domain == "aiops":
                return kb.id
        return kbs[0].id


def _render_diagnostic_case_markdown(detail: WorkflowRunDetail) -> str:
    report = detail.report
    assert report is not None
    structured = report.structured
    root_cause = str(structured.get("rootCause") or "").strip()
    severity = str(structured.get("severity") or "medium")
    confidence = structured.get("confidence", 0.0)
    raw_rem = structured.get("remediation")
    remediation_lines = (
        [str(item).strip() for item in cast(list[Any], raw_rem) if str(item).strip()]
        if isinstance(raw_rem, list)
        else []
    )
    rem_block = "\n".join(
        f"{idx}. {line}" for idx, line in enumerate(remediation_lines, start=1)
    )
    evidence_block = "\n".join(
        f"- `{ev.id}` [{ev.source_type}] **{ev.title}**: {ev.summary}"
        for ev in detail.evidence
    )
    service_name = str(detail.run.input.get("serviceName") or "未指定")
    return (
        f"# 历史诊断案例: {detail.run.title}\n\n"
        f"- **诊断 ID**: `{detail.run.id}`\n"
        f"- **服务**: {service_name}\n"
        f"- **严重度**: `{severity}`\n"
        f"- **置信度**: `{confidence}`\n\n"
        f"## 根因结论\n\n{root_cause}\n\n"
        f"## 处置与恢复步骤\n\n{rem_block or '暂无'}\n\n"
        f"## 完整报告\n\n{report.markdown_content}\n\n"
        f"## 关联证据\n\n{evidence_block or '- 无'}\n"
    )
