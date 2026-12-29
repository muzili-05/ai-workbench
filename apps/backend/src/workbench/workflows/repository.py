"""Owner-scoped generic workflow run, step, evidence, and report repository."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from workbench.storage.models import (
    BackgroundJobModel,
    WorkflowEvidenceModel,
    WorkflowReportModel,
    WorkflowRunModel,
    WorkflowStepModel,
    ensure_utc,
    optional_utc,
)

WorkflowRunStatus = Literal[
    "queued",
    "running",
    "waiting_input",
    "succeeded",
    "failed",
    "cancelled",
]
TERMINAL_WORKFLOW_STATUSES: frozenset[str] = frozenset({"succeeded", "failed", "cancelled"})


@dataclass(frozen=True, slots=True)
class WorkflowRunRecord:
    id: str
    owner_user_id: str
    domain_id: str
    workflow_type: str
    thread_id: str
    job_id: str | None
    status: WorkflowRunStatus
    title: str
    input: dict[str, Any]
    plan: list[dict[str, Any]]
    interrupt_payload: dict[str, Any] | None
    output: dict[str, Any] | None
    error_message: str | None
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


@dataclass(frozen=True, slots=True)
class WorkflowStepRecord:
    id: str
    run_id: str
    owner_user_id: str
    step_index: int
    node_name: str
    title: str
    status: str
    tool_name: str | None
    input: dict[str, Any]
    output: dict[str, Any]
    latency_ms: int | None
    created_at: datetime
    finished_at: datetime | None


@dataclass(frozen=True, slots=True)
class WorkflowEvidenceRecord:
    id: str
    run_id: str
    owner_user_id: str
    step_id: str | None
    source_type: str
    title: str
    summary: str
    payload: dict[str, Any]
    created_at: datetime


@dataclass(frozen=True, slots=True)
class WorkflowReportRecord:
    id: str
    run_id: str
    owner_user_id: str
    title: str
    markdown_content: str
    structured: dict[str, Any]
    saved_document_id: str | None
    created_at: datetime
    updated_at: datetime


class WorkflowRepository(Protocol):
    async def create_run(
        self,
        *,
        run_id: str,
        owner_user_id: str,
        domain_id: str,
        workflow_type: str,
        thread_id: str,
        job_id: str | None,
        title: str,
        input_payload: Mapping[str, Any],
        now: datetime,
        session: AsyncSession | None = None,
    ) -> WorkflowRunRecord: ...

    async def get_run(self, *, owner_user_id: str, run_id: str) -> WorkflowRunRecord | None: ...

    async def list_runs(
        self,
        *,
        owner_user_id: str,
        domain_id: str | None = None,
        workflow_type: str | None = None,
        status: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[WorkflowRunRecord], int]: ...

    async def update_run(
        self,
        *,
        owner_user_id: str,
        run_id: str,
        status: WorkflowRunStatus | None = None,
        job_id: str | None = None,
        plan: Sequence[Mapping[str, Any]] | None = None,
        interrupt_payload: Mapping[str, Any] | None = None,
        clear_interrupt: bool = False,
        output: Mapping[str, Any] | None = None,
        error_message: str | None = None,
        clear_error: bool = False,
        started_at: datetime | None = None,
        finished_at: datetime | None = None,
        now: datetime,
        session: AsyncSession | None = None,
    ) -> WorkflowRunRecord | None: ...

    async def transition_run(
        self,
        *,
        owner_user_id: str,
        run_id: str,
        expected_statuses: Sequence[str] | None = None,
        expected_job_id: str | None = None,
        expected_lease_owner: str | None = None,
        status: WorkflowRunStatus | None = None,
        job_id: str | None = None,
        plan: Sequence[Mapping[str, Any]] | None = None,
        interrupt_payload: Mapping[str, Any] | None = None,
        clear_interrupt: bool = False,
        output: Mapping[str, Any] | None = None,
        error_message: str | None = None,
        clear_error: bool = False,
        started_at: datetime | None = None,
        finished_at: datetime | None = None,
        now: datetime,
        session: AsyncSession | None = None,
    ) -> WorkflowRunRecord | None: ...

    async def upsert_step(
        self,
        *,
        step_id: str,
        run_id: str,
        owner_user_id: str,
        step_index: int,
        node_name: str,
        title: str,
        status: str,
        tool_name: str | None,
        input_payload: Mapping[str, Any],
        output_payload: Mapping[str, Any],
        latency_ms: int | None,
        now: datetime,
        finished_at: datetime | None = None,
    ) -> WorkflowStepRecord: ...

    async def list_steps(
        self,
        *,
        owner_user_id: str,
        run_id: str,
    ) -> list[WorkflowStepRecord]: ...

    async def add_evidence(
        self,
        *,
        evidence_id: str,
        run_id: str,
        owner_user_id: str,
        step_id: str | None,
        source_type: str,
        title: str,
        summary: str,
        payload: Mapping[str, Any],
        now: datetime,
        session: AsyncSession | None = None,
    ) -> WorkflowEvidenceRecord: ...

    async def list_evidence(
        self,
        *,
        owner_user_id: str,
        run_id: str,
    ) -> list[WorkflowEvidenceRecord]: ...

    async def upsert_report(
        self,
        *,
        report_id: str,
        run_id: str,
        owner_user_id: str,
        title: str,
        markdown_content: str,
        structured: Mapping[str, Any],
        now: datetime,
    ) -> WorkflowReportRecord: ...

    async def get_report(
        self,
        *,
        owner_user_id: str,
        run_id: str,
    ) -> WorkflowReportRecord | None: ...

    async def link_saved_document(
        self,
        *,
        owner_user_id: str,
        run_id: str,
        document_id: str,
        now: datetime,
    ) -> WorkflowReportRecord | None: ...


class SqlAlchemyWorkflowRepository:
    """Owner-scoped SQLAlchemy persistence for generic multi-domain workflows."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def create_run(
        self,
        *,
        run_id: str,
        owner_user_id: str,
        domain_id: str,
        workflow_type: str,
        thread_id: str,
        job_id: str | None,
        title: str,
        input_payload: Mapping[str, Any],
        now: datetime,
        session: AsyncSession | None = None,
    ) -> WorkflowRunRecord:
        model = WorkflowRunModel(
            id=run_id,
            owner_user_id=owner_user_id,
            domain_id=domain_id,
            workflow_type=workflow_type,
            thread_id=thread_id,
            job_id=job_id,
            status="queued",
            title=title[:200],
            input_json=dict(input_payload),
            plan_json=[],
            interrupt_payload_json=None,
            output_json=None,
            error_message=None,
            created_at=now,
            updated_at=now,
            started_at=None,
            finished_at=None,
        )
        if session is not None:
            session.add(model)
            await session.flush()
            return _to_run(model)
        async with self._session_factory() as own_session:
            own_session.add(model)
            await own_session.commit()
        return _to_run(model)

    async def get_run(self, *, owner_user_id: str, run_id: str) -> WorkflowRunRecord | None:
        stmt = sa.select(WorkflowRunModel).where(
            WorkflowRunModel.id == run_id,
            WorkflowRunModel.owner_user_id == owner_user_id,
        )
        async with self._session_factory() as session:
            row = (await session.execute(stmt)).scalar_one_or_none()
            return _to_run(row) if row is not None else None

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
        filters: list[Any] = [WorkflowRunModel.owner_user_id == owner_user_id]
        if domain_id is not None:
            filters.append(WorkflowRunModel.domain_id == domain_id)
        if workflow_type is not None:
            filters.append(WorkflowRunModel.workflow_type == workflow_type)
        if status is not None:
            filters.append(WorkflowRunModel.status == status)

        async with self._session_factory() as session:
            total_stmt = sa.select(sa.func.count()).select_from(WorkflowRunModel).where(*filters)
            total = int((await session.execute(total_stmt)).scalar_one())
            stmt = (
                sa.select(WorkflowRunModel)
                .where(*filters)
                .order_by(WorkflowRunModel.created_at.desc())
                .limit(limit)
                .offset(offset)
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [_to_run(item) for item in rows], total

    async def update_run(
        self,
        *,
        owner_user_id: str,
        run_id: str,
        status: WorkflowRunStatus | None = None,
        job_id: str | None = None,
        plan: Sequence[Mapping[str, Any]] | None = None,
        interrupt_payload: Mapping[str, Any] | None = None,
        clear_interrupt: bool = False,
        output: Mapping[str, Any] | None = None,
        error_message: str | None = None,
        clear_error: bool = False,
        started_at: datetime | None = None,
        finished_at: datetime | None = None,
        now: datetime,
        session: AsyncSession | None = None,
    ) -> WorkflowRunRecord | None:
        async def _apply(active_session: AsyncSession) -> WorkflowRunRecord | None:
            stmt = sa.select(WorkflowRunModel).where(
                WorkflowRunModel.id == run_id,
                WorkflowRunModel.owner_user_id == owner_user_id,
            )
            row = (await active_session.execute(stmt)).scalar_one_or_none()
            if row is None:
                return None
            if status is not None:
                row.status = status
            if job_id is not None:
                row.job_id = job_id
            if plan is not None:
                row.plan_json = [dict(step) for step in plan]
            if clear_interrupt:
                row.interrupt_payload_json = None
            elif interrupt_payload is not None:
                row.interrupt_payload_json = dict(interrupt_payload)
            if output is not None:
                row.output_json = dict(output)
            if clear_error:
                row.error_message = None
            elif error_message is not None:
                row.error_message = error_message[:1000]
            if started_at is not None and row.started_at is None:
                row.started_at = started_at
            if finished_at is not None:
                row.finished_at = finished_at
            row.updated_at = now
            await active_session.flush()
            return _to_run(row)

        if session is not None:
            return await _apply(session)
        async with self._session_factory() as own_session:
            updated = await _apply(own_session)
            if updated is not None:
                await own_session.commit()
            return updated

    async def transition_run(
        self,
        *,
        owner_user_id: str,
        run_id: str,
        expected_statuses: Sequence[str] | None = None,
        expected_job_id: str | None = None,
        expected_lease_owner: str | None = None,
        status: WorkflowRunStatus | None = None,
        job_id: str | None = None,
        plan: Sequence[Mapping[str, Any]] | None = None,
        interrupt_payload: Mapping[str, Any] | None = None,
        clear_interrupt: bool = False,
        output: Mapping[str, Any] | None = None,
        error_message: str | None = None,
        clear_error: bool = False,
        started_at: datetime | None = None,
        finished_at: datetime | None = None,
        now: datetime,
        session: AsyncSession | None = None,
    ) -> WorkflowRunRecord | None:
        filters: list[Any] = [
            WorkflowRunModel.id == run_id,
            WorkflowRunModel.owner_user_id == owner_user_id,
        ]
        if expected_statuses is not None:
            filters.append(WorkflowRunModel.status.in_(list(expected_statuses)))
        if expected_job_id is not None:
            filters.append(WorkflowRunModel.job_id == expected_job_id)
        if expected_lease_owner is not None:
            # Atomic lease fencing: reject stale attempts after another worker reclaimed the job.
            active_lease = sa.exists().where(
                BackgroundJobModel.id == WorkflowRunModel.job_id,
                BackgroundJobModel.status == "running",
                BackgroundJobModel.lease_owner == expected_lease_owner,
                BackgroundJobModel.lease_expires_at.is_not(None),
                BackgroundJobModel.lease_expires_at > now,
                BackgroundJobModel.cancel_requested.is_(False),
            )
            filters.append(active_lease)

        values: dict[str, Any] = {"updated_at": now}
        if status is not None:
            values["status"] = status
        if job_id is not None:
            values["job_id"] = job_id
        if plan is not None:
            values["plan_json"] = [dict(step) for step in plan]
        if clear_interrupt:
            values["interrupt_payload_json"] = None
        elif interrupt_payload is not None:
            values["interrupt_payload_json"] = dict(interrupt_payload)
        if output is not None:
            values["output_json"] = dict(output)
        if clear_error:
            values["error_message"] = None
        elif error_message is not None:
            values["error_message"] = error_message[:1000]
        if started_at is not None:
            values["started_at"] = sa.func.coalesce(WorkflowRunModel.started_at, started_at)
        if finished_at is not None:
            values["finished_at"] = finished_at

        stmt = (
            sa.update(WorkflowRunModel)
            .where(*filters)
            .values(**values)
            .returning(WorkflowRunModel)
        )
        if session is not None:
            row = (await session.execute(stmt)).scalar_one_or_none()
            return _to_run(row) if row is not None else None
        async with self._session_factory() as own_session:
            row = (await own_session.execute(stmt)).scalar_one_or_none()
            if row is None:
                return None
            await own_session.commit()
            return _to_run(row)

    async def upsert_step(
        self,
        *,
        step_id: str,
        run_id: str,
        owner_user_id: str,
        step_index: int,
        node_name: str,
        title: str,
        status: str,
        tool_name: str | None,
        input_payload: Mapping[str, Any],
        output_payload: Mapping[str, Any],
        latency_ms: int | None,
        now: datetime,
        finished_at: datetime | None = None,
    ) -> WorkflowStepRecord:
        async with self._session_factory() as session:
            existing = await session.get(WorkflowStepModel, step_id)
            if existing is not None:
                existing.status = status
                existing.title = title[:200]
                existing.tool_name = tool_name[:128] if tool_name is not None else None
                existing.output_json = dict(output_payload)
                existing.latency_ms = latency_ms
                existing.finished_at = finished_at
                await session.commit()
                return _to_step(existing)
            model = WorkflowStepModel(
                id=step_id,
                run_id=run_id,
                owner_user_id=owner_user_id,
                step_index=step_index,
                node_name=node_name[:64],
                title=title[:200],
                status=status[:32],
                tool_name=tool_name[:128] if tool_name is not None else None,
                input_json=dict(input_payload),
                output_json=dict(output_payload),
                latency_ms=latency_ms,
                created_at=now,
                finished_at=finished_at,
            )
            session.add(model)
            await session.commit()
            return _to_step(model)

    async def list_steps(
        self,
        *,
        owner_user_id: str,
        run_id: str,
    ) -> list[WorkflowStepRecord]:
        stmt = (
            sa.select(WorkflowStepModel)
            .where(
                WorkflowStepModel.run_id == run_id,
                WorkflowStepModel.owner_user_id == owner_user_id,
            )
            .order_by(WorkflowStepModel.step_index.asc(), WorkflowStepModel.created_at.asc())
        )
        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).scalars().all()
            return [_to_step(item) for item in rows]

    async def add_evidence(
        self,
        *,
        evidence_id: str,
        run_id: str,
        owner_user_id: str,
        step_id: str | None,
        source_type: str,
        title: str,
        summary: str,
        payload: Mapping[str, Any],
        now: datetime,
        session: AsyncSession | None = None,
    ) -> WorkflowEvidenceRecord:
        async def _apply(active_session: AsyncSession) -> WorkflowEvidenceRecord:
            existing = await active_session.get(WorkflowEvidenceModel, evidence_id)
            if existing is not None:
                return _to_evidence(existing)
            model = WorkflowEvidenceModel(
                id=evidence_id,
                run_id=run_id,
                owner_user_id=owner_user_id,
                step_id=step_id,
                source_type=source_type[:32],
                title=title[:240],
                summary=summary,
                payload_json=dict(payload),
                created_at=now,
            )
            active_session.add(model)
            await active_session.flush()
            return _to_evidence(model)

        if session is not None:
            return await _apply(session)
        async with self._session_factory() as own_session:
            record = await _apply(own_session)
            await own_session.commit()
            return record

    async def list_evidence(
        self,
        *,
        owner_user_id: str,
        run_id: str,
    ) -> list[WorkflowEvidenceRecord]:
        stmt = (
            sa.select(WorkflowEvidenceModel)
            .where(
                WorkflowEvidenceModel.run_id == run_id,
                WorkflowEvidenceModel.owner_user_id == owner_user_id,
            )
            .order_by(WorkflowEvidenceModel.created_at.asc())
        )
        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).scalars().all()
            return [_to_evidence(item) for item in rows]

    async def upsert_report(
        self,
        *,
        report_id: str,
        run_id: str,
        owner_user_id: str,
        title: str,
        markdown_content: str,
        structured: Mapping[str, Any],
        now: datetime,
    ) -> WorkflowReportRecord:
        async with self._session_factory() as session:
            stmt = sa.select(WorkflowReportModel).where(
                WorkflowReportModel.run_id == run_id,
                WorkflowReportModel.owner_user_id == owner_user_id,
            )
            existing = (await session.execute(stmt)).scalar_one_or_none()
            if existing is not None:
                existing.title = title[:240]
                existing.markdown_content = markdown_content
                existing.structured_json = dict(structured)
                existing.updated_at = now
                await session.commit()
                return _to_report(existing)

            model = WorkflowReportModel(
                id=report_id,
                run_id=run_id,
                owner_user_id=owner_user_id,
                title=title[:240],
                markdown_content=markdown_content,
                structured_json=dict(structured),
                saved_document_id=None,
                created_at=now,
                updated_at=now,
            )
            session.add(model)
            await session.commit()
            return _to_report(model)

    async def get_report(
        self,
        *,
        owner_user_id: str,
        run_id: str,
    ) -> WorkflowReportRecord | None:
        stmt = sa.select(WorkflowReportModel).where(
            WorkflowReportModel.run_id == run_id,
            WorkflowReportModel.owner_user_id == owner_user_id,
        )
        async with self._session_factory() as session:
            row = (await session.execute(stmt)).scalar_one_or_none()
            return _to_report(row) if row is not None else None

    async def link_saved_document(
        self,
        *,
        owner_user_id: str,
        run_id: str,
        document_id: str,
        now: datetime,
    ) -> WorkflowReportRecord | None:
        async with self._session_factory() as session:
            stmt = sa.select(WorkflowReportModel).where(
                WorkflowReportModel.run_id == run_id,
                WorkflowReportModel.owner_user_id == owner_user_id,
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                return None
            row.saved_document_id = document_id
            row.updated_at = now
            await session.commit()
            return _to_report(row)


def _to_run(model: WorkflowRunModel) -> WorkflowRunRecord:
    raw = model.status
    status: WorkflowRunStatus = (
        raw
        if raw in {"queued", "running", "waiting_input", "succeeded", "failed", "cancelled"}
        else "failed"
    )  # type: ignore[assignment]
    return WorkflowRunRecord(
        id=model.id,
        owner_user_id=model.owner_user_id,
        domain_id=model.domain_id,
        workflow_type=model.workflow_type,
        thread_id=model.thread_id,
        job_id=model.job_id,
        status=status,
        title=model.title,
        input=dict(model.input_json),
        plan=[dict(step) for step in model.plan_json],
        interrupt_payload=(
            dict(model.interrupt_payload_json)
            if model.interrupt_payload_json is not None
            else None
        ),
        output=dict(model.output_json) if model.output_json is not None else None,
        error_message=model.error_message,
        created_at=ensure_utc(model.created_at),
        updated_at=ensure_utc(model.updated_at),
        started_at=optional_utc(model.started_at),
        finished_at=optional_utc(model.finished_at),
    )


def _to_step(model: WorkflowStepModel) -> WorkflowStepRecord:
    return WorkflowStepRecord(
        id=model.id,
        run_id=model.run_id,
        owner_user_id=model.owner_user_id,
        step_index=int(model.step_index),
        node_name=model.node_name,
        title=model.title,
        status=model.status,
        tool_name=model.tool_name,
        input=dict(model.input_json),
        output=dict(model.output_json),
        latency_ms=model.latency_ms,
        created_at=ensure_utc(model.created_at),
        finished_at=optional_utc(model.finished_at),
    )


def _to_evidence(model: WorkflowEvidenceModel) -> WorkflowEvidenceRecord:
    return WorkflowEvidenceRecord(
        id=model.id,
        run_id=model.run_id,
        owner_user_id=model.owner_user_id,
        step_id=model.step_id,
        source_type=model.source_type,
        title=model.title,
        summary=model.summary,
        payload=dict(model.payload_json),
        created_at=ensure_utc(model.created_at),
    )


def _to_report(model: WorkflowReportModel) -> WorkflowReportRecord:
    return WorkflowReportRecord(
        id=model.id,
        run_id=model.run_id,
        owner_user_id=model.owner_user_id,
        title=model.title,
        markdown_content=model.markdown_content,
        structured=dict(model.structured_json),
        saved_document_id=model.saved_document_id,
        created_at=ensure_utc(model.created_at),
        updated_at=ensure_utc(model.updated_at),
    )
