"""Generic LangGraph durable workflow engine supporting crash resume and interrupt/resume."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol, cast
from uuid import uuid4

from workbench.errors import AppError
from workbench.jobs.repository import BackgroundJobRecord
from workbench.jobs.runtime import BackgroundJobRuntime, JobCancelledError, JobContext
from workbench.observability import redact_text
from workbench.storage.database import UnitOfWork
from workbench.storage.models import utc_now
from workbench.workflows.checkpointer import AsyncSqliteCheckpointerManager
from workbench.workflows.repository import (
    TERMINAL_WORKFLOW_STATUSES,
    WorkflowEvidenceRecord,
    WorkflowReportRecord,
    WorkflowRepository,
    WorkflowRunRecord,
    WorkflowStepRecord,
)

JOB_TYPE_WORKFLOW_RUN = "workflow.run"


class WorkflowExecutionBridge:
    """Run-scoped persistence & SSE bridge injected into LangGraph nodes via ContextVar."""

    def __init__(
        self,
        *,
        run: WorkflowRunRecord,
        job_context: JobContext,
        repository: WorkflowRepository,
        clock: Callable[[], datetime],
    ) -> None:
        self.run = run
        self.job_context = job_context
        self._repo = repository
        self._clock = clock

    async def raise_if_cancelled(self) -> None:
        await self.job_context.raise_if_cancelled()

    async def emit(self, event_type: str, payload: Mapping[str, Any]) -> None:
        await self.job_context.emit(event_type, payload)

    async def save_plan(self, plan: Sequence[Mapping[str, Any]]) -> None:
        await self._repo.update_run(
            owner_user_id=self.run.owner_user_id,
            run_id=self.run.id,
            plan=plan,
            now=self._clock(),
        )
        await self.emit(
            "workflow.plan",
            {"runId": self.run.id, "steps": [dict(step) for step in plan]},
        )

    async def record_step(
        self,
        *,
        step_id: str,
        step_index: int,
        node_name: str,
        title: str,
        status: str,
        tool_name: str | None = None,
        input_payload: Mapping[str, Any] | None = None,
        output_payload: Mapping[str, Any] | None = None,
        latency_ms: int | None = None,
        finished: bool = False,
    ) -> WorkflowStepRecord:
        now = self._clock()
        record = await self._repo.upsert_step(
            step_id=step_id,
            run_id=self.run.id,
            owner_user_id=self.run.owner_user_id,
            step_index=step_index,
            node_name=node_name,
            title=title,
            status=status,
            tool_name=tool_name,
            input_payload=input_payload or {},
            output_payload=output_payload or {},
            latency_ms=latency_ms,
            now=now,
            finished_at=now if finished else None,
        )
        await self.emit(
            "workflow.step",
            {
                "runId": self.run.id,
                "stepId": record.id,
                "stepIndex": record.step_index,
                "nodeName": record.node_name,
                "title": record.title,
                "status": record.status,
                "toolName": record.tool_name,
                "latencyMs": record.latency_ms,
            },
        )
        return record

    async def record_evidence(
        self,
        *,
        evidence_id: str | None = None,
        step_id: str | None = None,
        source_type: str,
        title: str,
        summary: str,
        payload: Mapping[str, Any] | None = None,
    ) -> WorkflowEvidenceRecord:
        ev_id = evidence_id or f"ev_{uuid4().hex}"
        record = await self._repo.add_evidence(
            evidence_id=ev_id,
            run_id=self.run.id,
            owner_user_id=self.run.owner_user_id,
            step_id=step_id,
            source_type=source_type,
            title=title,
            summary=summary,
            payload=payload or {},
            now=self._clock(),
        )
        await self.emit(
            "workflow.evidence",
            {
                "runId": self.run.id,
                "evidenceId": record.id,
                "sourceType": record.source_type,
                "title": record.title,
                "summary": record.summary[:400],
            },
        )
        return record

    async def save_report(
        self,
        *,
        title: str,
        markdown_content: str,
        structured: Mapping[str, Any],
    ) -> WorkflowReportRecord:
        record = await self._repo.upsert_report(
            report_id=f"rpt_{uuid4().hex}",
            run_id=self.run.id,
            owner_user_id=self.run.owner_user_id,
            title=title,
            markdown_content=markdown_content,
            structured=structured,
            now=self._clock(),
        )
        await self.emit(
            "workflow.report",
            {
                "runId": self.run.id,
                "reportId": record.id,
                "title": record.title,
                "structured": record.structured,
            },
        )
        return record


_ACTIVE_BRIDGE: ContextVar[WorkflowExecutionBridge | None] = ContextVar(
    "workbench_active_workflow_bridge",
    default=None,
)


def get_active_workflow_bridge() -> WorkflowExecutionBridge:
    bridge = _ACTIVE_BRIDGE.get()
    if bridge is None:
        raise RuntimeError("No active WorkflowExecutionBridge in current execution context.")
    return bridge


class WorkflowDefinition(Protocol):
    @property
    def workflow_type(self) -> str: ...

    @property
    def domain_id(self) -> str: ...

    def build_graph(self, checkpointer: Any) -> Any: ...

    def build_initial_state(self, run: WorkflowRunRecord) -> dict[str, Any]: ...

    def extract_output(self, final_state: Mapping[str, Any]) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True)
class WorkflowRunDetail:
    run: WorkflowRunRecord
    steps: list[WorkflowStepRecord]
    evidence: list[WorkflowEvidenceRecord]
    report: WorkflowReportRecord | None


class WorkflowEngine:
    """Domain-agnostic LangGraph orchestrator backed by durable jobs & AsyncSqliteSaver."""

    def __init__(
        self,
        *,
        repository: WorkflowRepository,
        uow: UnitOfWork,
        job_runtime: BackgroundJobRuntime,
        checkpointer_manager: AsyncSqliteCheckpointerManager,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._repo = repository
        self._uow = uow
        self._job_runtime = job_runtime
        self._checkpointer_manager = checkpointer_manager
        self._clock = clock
        self._definitions: dict[str, WorkflowDefinition] = {}
        self._compiled_graphs: dict[str, Any] = {}
        self._compile_lock = asyncio.Lock()

    def register(self, definition: WorkflowDefinition) -> None:
        self._definitions[definition.workflow_type] = definition
        self._compiled_graphs.pop(definition.workflow_type, None)

    def is_registered(self, workflow_type: str) -> bool:
        return workflow_type in self._definitions

    def register_job_handlers(self) -> None:
        self._job_runtime.register(JOB_TYPE_WORKFLOW_RUN, self._handle_workflow_job)

    async def start_run(
        self,
        *,
        owner_user_id: str,
        workflow_type: str,
        title: str,
        input_payload: Mapping[str, Any],
        max_attempts: int = 2,
    ) -> tuple[WorkflowRunRecord, BackgroundJobRecord]:
        definition = self._definitions.get(workflow_type)
        if definition is None:
            raise AppError(
                "VALIDATION_INVALID_ARGUMENT",
                f"Workflow type '{workflow_type}' is not registered or enabled.",
            )
        now = self._clock()
        run_id = f"wfr_{uuid4().hex}"
        thread_id = f"thr_{run_id}"
        clean_title = title.strip()[:200] or workflow_type

        # Atomically enqueue durable job + create workflow run in ONE UnitOfWork transaction.
        async with self._uow.transaction() as session:
            job = await self._job_runtime.enqueue(
                owner_user_id=owner_user_id,
                job_type=JOB_TYPE_WORKFLOW_RUN,
                resource_id=run_id,
                payload={"runId": run_id, "workflowType": workflow_type, "mode": "start"},
                max_attempts=max_attempts,
                session=session,
            )
            run = await self._repo.create_run(
                run_id=run_id,
                owner_user_id=owner_user_id,
                domain_id=definition.domain_id,
                workflow_type=workflow_type,
                thread_id=thread_id,
                job_id=job.id,
                title=clean_title,
                input_payload=input_payload,
                now=now,
                session=session,
            )

        await self._job_runtime.notify_job_subscribers(job.id)
        self._job_runtime.notify_new_work()
        return run, job

    async def resume_run(
        self,
        *,
        owner_user_id: str,
        run_id: str,
        resume_value: Any,
    ) -> tuple[WorkflowRunRecord, BackgroundJobRecord]:
        run = await self.get_run(owner_user_id=owner_user_id, run_id=run_id)
        if run.status != "waiting_input":
            raise AppError(
                "BUSINESS_CONFLICT",
                f"Workflow run is in status '{run.status}' and cannot be resumed.",
            )
        now = self._clock()
        async with self._uow.transaction() as session:
            job = await self._job_runtime.enqueue(
                owner_user_id=owner_user_id,
                job_type=JOB_TYPE_WORKFLOW_RUN,
                resource_id=run.id,
                payload={
                    "runId": run.id,
                    "workflowType": run.workflow_type,
                    "mode": "resume",
                    "resumeValue": resume_value,
                },
                max_attempts=2,
                session=session,
            )
            # Atomic conditional transition binds expected_job_id so concurrent resumes or stale
            # resumes across multiple interrupts cannot hijack a newer job on the same thread_id.
            updated = await self._repo.transition_run(
                owner_user_id=owner_user_id,
                run_id=run.id,
                expected_statuses=("waiting_input",),
                expected_job_id=run.job_id,
                status="queued",
                job_id=job.id,
                clear_interrupt=True,
                clear_error=True,
                now=now,
                session=session,
            )
            if updated is None:
                raise AppError(
                    "BUSINESS_CONFLICT",
                    "Workflow run is no longer waiting for input and cannot be resumed.",
                )
            await self._repo.add_evidence(
                evidence_id=f"ev_{uuid4().hex}",
                run_id=run.id,
                owner_user_id=owner_user_id,
                step_id=None,
                source_type="user_input",
                title="人工交互恢复输入",
                summary=redact_text(str(resume_value))[:400],
                payload={"resumeValue": resume_value},
                now=now,
                session=session,
            )

        await self._job_runtime.notify_job_subscribers(job.id)
        self._job_runtime.notify_new_work()
        return updated, job

    async def cancel_run(
        self,
        *,
        owner_user_id: str,
        run_id: str,
        expected_job_id: str | None = None,
    ) -> WorkflowRunRecord:
        run = await self.get_run(owner_user_id=owner_user_id, run_id=run_id)
        if run.status in TERMINAL_WORKFLOW_STATUSES:
            return run
        if expected_job_id is not None and run.job_id != expected_job_id:
            # Historical job cancel request must never cancel a newer resumed run/job.
            return run
        now = self._clock()
        updated = await self._repo.transition_run(
            owner_user_id=owner_user_id,
            run_id=run.id,
            expected_statuses=("queued", "running", "waiting_input"),
            expected_job_id=expected_job_id,
            status="cancelled",
            clear_interrupt=True,
            finished_at=now,
            now=now,
        )
        if updated is None:
            latest = await self.get_run(owner_user_id=owner_user_id, run_id=run_id)
            return latest
        if updated.job_id is not None:
            await self._job_runtime.cancel(owner_user_id=owner_user_id, job_id=updated.job_id)
        return updated

    async def get_run(self, *, owner_user_id: str, run_id: str) -> WorkflowRunRecord:
        run = await self._repo.get_run(owner_user_id=owner_user_id, run_id=run_id)
        if run is None:
            raise AppError("RESOURCE_NOT_FOUND", "Workflow run not found.")
        return run

    async def get_run_detail(self, *, owner_user_id: str, run_id: str) -> WorkflowRunDetail:
        run = await self.get_run(owner_user_id=owner_user_id, run_id=run_id)
        steps = await self._repo.list_steps(owner_user_id=owner_user_id, run_id=run.id)
        evidence = await self._repo.list_evidence(owner_user_id=owner_user_id, run_id=run.id)
        report = await self._repo.get_report(owner_user_id=owner_user_id, run_id=run.id)
        return WorkflowRunDetail(run=run, steps=steps, evidence=evidence, report=report)

    async def list_runs(
        self,
        *,
        owner_user_id: str,
        domain_id: str | None = None,
        workflow_type: str | None = None,
        status: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[WorkflowRunRecord], int]:
        return await self._repo.list_runs(
            owner_user_id=owner_user_id,
            domain_id=domain_id,
            workflow_type=workflow_type,
            status=status,
            limit=limit,
            offset=offset,
        )

    async def _get_compiled_graph(self, workflow_type: str) -> tuple[WorkflowDefinition, Any]:
        definition = self._definitions.get(workflow_type)
        if definition is None:
            raise RuntimeError(f"Workflow definition '{workflow_type}' is not registered.")
        if workflow_type in self._compiled_graphs:
            return definition, self._compiled_graphs[workflow_type]
        async with self._compile_lock:
            if workflow_type not in self._compiled_graphs:
                checkpointer = await self._checkpointer_manager.get_checkpointer()
                self._compiled_graphs[workflow_type] = definition.build_graph(checkpointer)
            return definition, self._compiled_graphs[workflow_type]

    async def _handle_workflow_job(self, context: JobContext) -> Mapping[str, Any]:
        owner_user_id = context.job.owner_user_id
        run_id = str(context.job.payload.get("runId") or context.job.resource_id)
        mode = str(context.job.payload.get("mode") or "start")
        lease_owner = context.job.lease_owner
        now = self._clock()

        # Atomically claim active execution only when this job & active lease own the run.
        active_run = await self._repo.transition_run(
            owner_user_id=owner_user_id,
            run_id=run_id,
            expected_statuses=("queued", "running"),
            expected_job_id=context.job.id,
            expected_lease_owner=lease_owner,
            status="running",
            started_at=now,
            now=now,
        )
        if active_run is None:
            return {"runId": run_id, "skipped": True, "reason": "stale_or_cancelled"}

        config: dict[str, Any] = {"configurable": {"thread_id": active_run.thread_id}}
        bridge = WorkflowExecutionBridge(
            run=active_run,
            job_context=context,
            repository=self._repo,
            clock=self._clock,
        )
        token = _ACTIVE_BRIDGE.set(bridge)
        try:
            await context.raise_if_cancelled()
            definition, graph = await self._get_compiled_graph(active_run.workflow_type)

            # Distinguish: (1) pending interrupt resume, (2) pending checkpoint resume,
            # (3) already-completed checkpoint (do NOT re-run side effects!), (4) fresh start.
            existing_state: Any = await graph.aget_state(config)
            has_pending_interrupt = _extract_interrupt_payload(existing_state) is not None
            has_pending_next = bool(
                existing_state is not None and getattr(existing_state, "next", ())
            )
            already_completed_checkpoint = _is_completed_checkpoint(existing_state)

            if not already_completed_checkpoint:
                graph_input: Any
                if mode == "resume" and has_pending_interrupt:
                    from langgraph.types import Command

                    graph_input = Command(resume=context.job.payload.get("resumeValue"))
                elif has_pending_next:
                    graph_input = None
                else:
                    graph_input = definition.build_initial_state(active_run)

                async for _update in graph.astream(
                    graph_input, config=config, stream_mode="updates"
                ):
                    await context.raise_if_cancelled()

            snapshot: Any = await graph.aget_state(config)
            interrupt_payload = _extract_interrupt_payload(snapshot)
            if interrupt_payload is not None:
                transitioned = await self._repo.transition_run(
                    owner_user_id=owner_user_id,
                    run_id=active_run.id,
                    expected_statuses=("running",),
                    expected_job_id=context.job.id,
                    expected_lease_owner=lease_owner,
                    status="waiting_input",
                    interrupt_payload=interrupt_payload,
                    now=self._clock(),
                )
                if transitioned is None:
                    return {"runId": active_run.id, "skipped": True, "reason": "superseded"}
                await bridge.emit(
                    "workflow.interrupt",
                    {"runId": active_run.id, "interrupt": interrupt_payload},
                )
                return {
                    "runId": active_run.id,
                    "status": "waiting_input",
                    "interrupt": interrupt_payload,
                }

            raw_values: Any = getattr(snapshot, "values", {})
            final_state = (
                dict(cast(Mapping[str, Any], raw_values))
                if isinstance(raw_values, Mapping)
                else {}
            )
            output = definition.extract_output(final_state)
            transitioned = await self._repo.transition_run(
                owner_user_id=owner_user_id,
                run_id=active_run.id,
                expected_statuses=("running",),
                expected_job_id=context.job.id,
                expected_lease_owner=lease_owner,
                status="succeeded",
                output=output,
                clear_interrupt=True,
                finished_at=self._clock(),
                now=self._clock(),
            )
            if transitioned is None:
                return {"runId": active_run.id, "skipped": True, "reason": "superseded"}
            return {"runId": active_run.id, "status": "succeeded", "output": output}
        except JobCancelledError:
            # Explicit user cancellation transitions the run to cancelled only if still owned.
            await self._repo.transition_run(
                owner_user_id=owner_user_id,
                run_id=active_run.id,
                expected_statuses=("queued", "running", "waiting_input"),
                expected_job_id=context.job.id,
                status="cancelled",
                clear_interrupt=True,
                finished_at=self._clock(),
                now=self._clock(),
            )
            raise
        except asyncio.CancelledError:
            # Lease loss or graceful runtime shutdown: NEVER mark the workflow run cancelled so
            # another worker can safely reclaim the job and resume from checkpoint.
            raise
        except Exception as exc:
            err = redact_text(str(exc))[:1000] or exc.__class__.__name__
            is_final_attempt = context.job.attempt >= context.job.max_attempts
            await self._repo.transition_run(
                owner_user_id=owner_user_id,
                run_id=active_run.id,
                expected_statuses=("queued", "running"),
                expected_job_id=context.job.id,
                expected_lease_owner=lease_owner,
                status="failed" if is_final_attempt else "queued",
                error_message=err,
                finished_at=self._clock() if is_final_attempt else None,
                now=self._clock(),
            )
            raise
        finally:
            _ACTIVE_BRIDGE.reset(token)


def _is_completed_checkpoint(snapshot: Any) -> bool:
    """Return True if snapshot represents a persisted checkpoint that already reached END."""
    if snapshot is None:
        return False
    if getattr(snapshot, "next", ()):
        return False
    if _extract_interrupt_payload(snapshot) is not None:
        return False
    cfg = getattr(snapshot, "config", None)
    if isinstance(cfg, Mapping):
        configurable = cast(Mapping[str, Any], cfg).get("configurable")
        if isinstance(configurable, Mapping) and cast(Mapping[str, Any], configurable).get(
            "checkpoint_id"
        ):
            return True
    raw_values = getattr(snapshot, "values", None)
    return isinstance(raw_values, Mapping) and len(cast(Mapping[str, Any], raw_values)) > 0


def _extract_interrupt_payload(snapshot: Any) -> dict[str, Any] | None:
    if snapshot is None:
        return None
    interrupts = getattr(snapshot, "interrupts", None)
    if interrupts:
        first = interrupts[0]
        val: Any = getattr(first, "value", first)
        return dict(cast(Mapping[str, Any], val)) if isinstance(val, Mapping) else {"prompt": val}
    tasks = getattr(snapshot, "tasks", None) or ()
    for task in tasks:
        task_interrupts = getattr(task, "interrupts", None) or ()
        if task_interrupts:
            first = task_interrupts[0]
            val = getattr(first, "value", first)
            return (
                dict(cast(Mapping[str, Any], val)) if isinstance(val, Mapping) else {"prompt": val}
            )
    return None
