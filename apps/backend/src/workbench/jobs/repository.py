"""Background job repository protocol and atomic SQLAlchemy implementation."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal, Protocol
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from workbench.storage.models import (
    BackgroundJobEventModel,
    BackgroundJobModel,
    WorkflowRunModel,
    ensure_utc,
    optional_utc,
)

JobStatus = Literal["queued", "running", "succeeded", "failed", "cancelled"]
TERMINAL_JOB_STATUSES: frozenset[str] = frozenset({"succeeded", "failed", "cancelled"})


@dataclass(frozen=True, slots=True)
class BackgroundJobRecord:
    id: str
    owner_user_id: str
    job_type: str
    resource_id: str
    status: JobStatus
    attempt: int
    max_attempts: int
    lease_owner: str | None
    lease_expires_at: datetime | None
    next_run_at: datetime | None
    cancel_requested: bool
    request_id: str | None
    payload: dict[str, Any]
    result: dict[str, Any] | None
    error_message: str | None
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


@dataclass(frozen=True, slots=True)
class BackgroundJobEventRecord:
    id: str
    job_id: str
    owner_user_id: str
    sequence: int
    event_type: str
    payload: dict[str, Any]
    created_at: datetime


class BackgroundJobRepository(Protocol):
    async def enqueue(
        self,
        *,
        job_id: str,
        owner_user_id: str,
        job_type: str,
        resource_id: str,
        payload: Mapping[str, Any],
        max_attempts: int,
        request_id: str | None,
        now: datetime,
        session: AsyncSession | None = None,
    ) -> BackgroundJobRecord: ...

    async def get(self, *, owner_user_id: str, job_id: str) -> BackgroundJobRecord | None: ...

    async def get_internal(self, *, job_id: str) -> BackgroundJobRecord | None: ...

    async def list_for_owner(
        self,
        *,
        owner_user_id: str,
        status: str | None = None,
        job_type: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[BackgroundJobRecord], int]: ...

    async def reclaim_expired_leases(
        self,
        *,
        now: datetime,
        affected_job_ids_out: list[str] | None = None,
    ) -> tuple[int, int]: ...

    async def claim_next(
        self,
        *,
        worker_id: str,
        lease_seconds: int,
        now: datetime,
    ) -> BackgroundJobRecord | None: ...

    async def renew_lease(
        self,
        *,
        job_id: str,
        worker_id: str,
        lease_seconds: int,
        now: datetime,
    ) -> bool: ...

    async def release_lease(
        self,
        *,
        job_id: str,
        worker_id: str,
        now: datetime,
    ) -> bool: ...

    async def is_cancel_requested(self, *, job_id: str) -> bool: ...

    async def request_cancel(
        self,
        *,
        owner_user_id: str,
        job_id: str,
        now: datetime,
    ) -> BackgroundJobRecord | None: ...

    async def mark_succeeded(
        self,
        *,
        job_id: str,
        worker_id: str,
        result: Mapping[str, Any] | None,
        now: datetime,
    ) -> BackgroundJobRecord | None: ...

    async def mark_cancelled(
        self,
        *,
        job_id: str,
        worker_id: str,
        now: datetime,
    ) -> BackgroundJobRecord | None: ...

    async def mark_failed_or_retry(
        self,
        *,
        job_id: str,
        worker_id: str,
        error_message: str,
        retry_delay_seconds: float,
        now: datetime,
    ) -> BackgroundJobRecord | None: ...

    async def append_event(
        self,
        *,
        job_id: str,
        owner_user_id: str,
        event_type: str,
        payload: Mapping[str, Any],
        now: datetime,
    ) -> BackgroundJobEventRecord: ...

    async def list_events(
        self,
        *,
        owner_user_id: str,
        job_id: str,
        after_sequence: int = 0,
        limit: int = 500,
    ) -> list[BackgroundJobEventRecord]: ...


class SqlAlchemyBackgroundJobRepository:
    """Durable SQLAlchemy job repository with atomic fencing and transactional events."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def enqueue(
        self,
        *,
        job_id: str,
        owner_user_id: str,
        job_type: str,
        resource_id: str,
        payload: Mapping[str, Any],
        max_attempts: int,
        request_id: str | None,
        now: datetime,
        session: AsyncSession | None = None,
    ) -> BackgroundJobRecord:
        model = BackgroundJobModel(
            id=job_id,
            owner_user_id=owner_user_id,
            job_type=job_type,
            resource_id=resource_id,
            status="queued",
            attempt=0,
            max_attempts=max_attempts,
            lease_owner=None,
            lease_expires_at=None,
            next_run_at=now,
            cancel_requested=False,
            request_id=request_id,
            payload_json=dict(payload),
            result_json=None,
            error_message=None,
            created_at=now,
            updated_at=now,
            started_at=None,
            finished_at=None,
        )
        initial_event = BackgroundJobEventModel(
            id=f"evt_{uuid4().hex}",
            job_id=job_id,
            owner_user_id=owner_user_id,
            sequence=1,
            event_type="job.status",
            payload_json={"status": "queued", "attempt": 0},
            created_at=now,
        )
        if session is not None:
            session.add(model)
            await session.flush()
            session.add(initial_event)
            await session.flush()
            return _to_job_record(model)

        async with self._session_factory() as own_session:
            own_session.add(model)
            await own_session.flush()
            own_session.add(initial_event)
            await own_session.commit()
        return _to_job_record(model)

    async def get(self, *, owner_user_id: str, job_id: str) -> BackgroundJobRecord | None:
        stmt = sa.select(BackgroundJobModel).where(
            BackgroundJobModel.id == job_id,
            BackgroundJobModel.owner_user_id == owner_user_id,
        )
        async with self._session_factory() as session:
            row = (await session.execute(stmt)).scalar_one_or_none()
            return _to_job_record(row) if row is not None else None

    async def get_internal(self, *, job_id: str) -> BackgroundJobRecord | None:
        stmt = sa.select(BackgroundJobModel).where(BackgroundJobModel.id == job_id)
        async with self._session_factory() as session:
            row = (await session.execute(stmt)).scalar_one_or_none()
            return _to_job_record(row) if row is not None else None

    async def list_for_owner(
        self,
        *,
        owner_user_id: str,
        status: str | None = None,
        job_type: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[BackgroundJobRecord], int]:
        filters = [BackgroundJobModel.owner_user_id == owner_user_id]
        if status is not None:
            filters.append(BackgroundJobModel.status == status)
        if job_type is not None:
            filters.append(BackgroundJobModel.job_type == job_type)

        async with self._session_factory() as session:
            total_stmt = sa.select(sa.func.count()).select_from(BackgroundJobModel).where(*filters)
            total = int((await session.execute(total_stmt)).scalar_one())

            items_stmt = (
                sa.select(BackgroundJobModel)
                .where(*filters)
                .order_by(BackgroundJobModel.created_at.desc())
                .limit(limit)
                .offset(offset)
            )
            rows = (await session.execute(items_stmt)).scalars().all()
            return [_to_job_record(item) for item in rows], total

    async def reclaim_expired_leases(
        self,
        *,
        now: datetime,
        affected_job_ids_out: list[str] | None = None,
    ) -> tuple[int, int]:
        """Atomically reclaim expired leases using per-lease fencing and transactional events."""
        async with self._session_factory() as session:
            expired_stmt = sa.select(
                BackgroundJobModel.id,
                BackgroundJobModel.lease_owner,
            ).where(
                BackgroundJobModel.status == "running",
                BackgroundJobModel.lease_owner.is_not(None),
                BackgroundJobModel.lease_expires_at.is_not(None),
                BackgroundJobModel.lease_expires_at <= now,
            )
            candidates = (await session.execute(expired_stmt)).all()

        if not candidates:
            return 0, 0

        requeued = 0
        failed = 0
        for job_id, lease_owner in candidates:
            if lease_owner is None:
                continue
            outcome = await self._reclaim_single_expired_lease(
                job_id=job_id,
                lease_owner=lease_owner,
                now=now,
            )
            if outcome == "requeued":
                requeued += 1
                if affected_job_ids_out is not None:
                    affected_job_ids_out.append(job_id)
            elif outcome in {"failed", "cancelled"}:
                failed += 1
                if affected_job_ids_out is not None:
                    affected_job_ids_out.append(job_id)

        return requeued, failed

    async def _reclaim_single_expired_lease(
        self,
        *,
        job_id: str,
        lease_owner: str,
        now: datetime,
    ) -> Literal["requeued", "failed", "cancelled", "none"]:
        base_where = (
            BackgroundJobModel.id == job_id,
            BackgroundJobModel.status == "running",
            BackgroundJobModel.lease_owner == lease_owner,
            BackgroundJobModel.lease_expires_at.is_not(None),
            BackgroundJobModel.lease_expires_at <= now,
        )
        async with self._session_factory() as session:
            # 1. Cancelled while expired -> mark cancelled atomically.
            cancel_stmt = (
                sa.update(BackgroundJobModel)
                .where(*base_where, BackgroundJobModel.cancel_requested.is_(True))
                .values(
                    status="cancelled",
                    finished_at=now,
                    lease_owner=None,
                    lease_expires_at=None,
                    updated_at=now,
                )
                .returning(BackgroundJobModel)
            )
            cancelled_row = (await session.execute(cancel_stmt)).scalar_one_or_none()
            if cancelled_row is not None:
                await session.execute(
                    sa.update(WorkflowRunModel)
                    .where(
                        WorkflowRunModel.job_id == cancelled_row.id,
                        WorkflowRunModel.status.in_(("queued", "running")),
                    )
                    .values(
                        status="cancelled",
                        interrupt_payload_json=None,
                        finished_at=now,
                        updated_at=now,
                    )
                )
                await _append_event_in_session(
                    session,
                    job_id=cancelled_row.id,
                    owner_user_id=cancelled_row.owner_user_id,
                    event_type="job.status",
                    payload={"status": "cancelled", "reason": "lease_expired"},
                    now=now,
                )
                await session.commit()
                return "cancelled"

            # 2. Exhausted max_attempts -> mark failed atomically + emit job.error event.
            error_msg = "Job exceeded max attempts after lease expiration."
            fail_stmt = (
                sa.update(BackgroundJobModel)
                .where(
                    *base_where,
                    BackgroundJobModel.cancel_requested.is_(False),
                    BackgroundJobModel.attempt >= BackgroundJobModel.max_attempts,
                )
                .values(
                    status="failed",
                    finished_at=now,
                    lease_owner=None,
                    lease_expires_at=None,
                    error_message=error_msg,
                    updated_at=now,
                )
                .returning(BackgroundJobModel)
            )
            failed_row = (await session.execute(fail_stmt)).scalar_one_or_none()
            if failed_row is not None:
                # Synchronize any workflow run pinned to this exhausted job atomically so it
                # never remains orphaned in 'running' state after max attempts expire.
                await session.execute(
                    sa.update(WorkflowRunModel)
                    .where(
                        WorkflowRunModel.job_id == failed_row.id,
                        WorkflowRunModel.status.in_(("queued", "running")),
                    )
                    .values(
                        status="failed",
                        error_message=error_msg,
                        finished_at=now,
                        updated_at=now,
                    )
                )
                await _append_event_in_session(
                    session,
                    job_id=failed_row.id,
                    owner_user_id=failed_row.owner_user_id,
                    event_type="job.error",
                    payload={
                        "status": "failed",
                        "attempt": failed_row.attempt,
                        "error": error_msg,
                    },
                    now=now,
                )
                await session.commit()
                return "failed"

            # 3. Remaining attempts & not cancelled -> requeue atomically.
            requeue_stmt = (
                sa.update(BackgroundJobModel)
                .where(
                    *base_where,
                    BackgroundJobModel.cancel_requested.is_(False),
                    BackgroundJobModel.attempt < BackgroundJobModel.max_attempts,
                )
                .values(
                    status="queued",
                    lease_owner=None,
                    lease_expires_at=None,
                    next_run_at=now,
                    updated_at=now,
                )
                .returning(BackgroundJobModel)
            )
            requeued_row = (await session.execute(requeue_stmt)).scalar_one_or_none()
            if requeued_row is not None:
                await _append_event_in_session(
                    session,
                    job_id=requeued_row.id,
                    owner_user_id=requeued_row.owner_user_id,
                    event_type="job.status",
                    payload={
                        "status": "queued",
                        "attempt": requeued_row.attempt,
                        "reason": "lease_reclaimed",
                    },
                    now=now,
                )
                await session.commit()
                return "requeued"

            await session.rollback()
            return "none"

    async def claim_next(
        self,
        *,
        worker_id: str,
        lease_seconds: int,
        now: datetime,
    ) -> BackgroundJobRecord | None:
        """Read-first claim with unique per-claim lease token and atomic UPDATE RETURNING."""
        async with self._session_factory() as session:
            dialect = session.bind.dialect.name if session.bind is not None else "sqlite"
            candidate_stmt = (
                sa.select(BackgroundJobModel.id)
                .where(
                    BackgroundJobModel.status == "queued",
                    BackgroundJobModel.cancel_requested.is_(False),
                    BackgroundJobModel.attempt < BackgroundJobModel.max_attempts,
                    sa.or_(
                        BackgroundJobModel.next_run_at.is_(None),
                        BackgroundJobModel.next_run_at <= now,
                    ),
                )
                .order_by(BackgroundJobModel.created_at.asc())
                .limit(1)
            )
            if dialect != "sqlite":
                candidate_stmt = candidate_stmt.with_for_update(skip_locked=True)

            job_id = (await session.execute(candidate_stmt)).scalar_one_or_none()
            if job_id is None:
                return None

            lease_token = f"{worker_id}:{uuid4().hex[:12]}"
            lease_expires_at = now + timedelta(seconds=lease_seconds)
            claim_stmt = (
                sa.update(BackgroundJobModel)
                .where(
                    BackgroundJobModel.id == job_id,
                    BackgroundJobModel.status == "queued",
                    BackgroundJobModel.cancel_requested.is_(False),
                    BackgroundJobModel.attempt < BackgroundJobModel.max_attempts,
                    sa.or_(
                        BackgroundJobModel.next_run_at.is_(None),
                        BackgroundJobModel.next_run_at <= now,
                    ),
                )
                .values(
                    status="running",
                    attempt=BackgroundJobModel.attempt + 1,
                    lease_owner=lease_token,
                    lease_expires_at=lease_expires_at,
                    started_at=sa.func.coalesce(BackgroundJobModel.started_at, now),
                    updated_at=now,
                )
                .returning(BackgroundJobModel)
            )
            claimed_row = (await session.execute(claim_stmt)).scalar_one_or_none()
            if claimed_row is None:
                await session.rollback()
                return None

            await _append_event_in_session(
                session,
                job_id=claimed_row.id,
                owner_user_id=claimed_row.owner_user_id,
                event_type="job.status",
                payload={"status": "running", "attempt": claimed_row.attempt},
                now=now,
            )
            record = _to_job_record(claimed_row)
            await session.commit()
            return record

    async def renew_lease(
        self,
        *,
        job_id: str,
        worker_id: str,
        lease_seconds: int,
        now: datetime,
    ) -> bool:
        """Atomically renew a lease ONLY if it is still running, owned, and unexpired."""
        stmt = (
            sa.update(BackgroundJobModel)
            .where(
                BackgroundJobModel.id == job_id,
                BackgroundJobModel.status == "running",
                BackgroundJobModel.lease_owner == worker_id,
                BackgroundJobModel.lease_expires_at.is_not(None),
                BackgroundJobModel.lease_expires_at > now,
            )
            .values(
                lease_expires_at=now + timedelta(seconds=lease_seconds),
                updated_at=now,
            )
            .returning(BackgroundJobModel.id)
        )
        async with self._session_factory() as session:
            renewed_id = (await session.execute(stmt)).scalar_one_or_none()
            if renewed_id is None:
                await session.rollback()
                return False
            await session.commit()
            return True

    async def release_lease(
        self,
        *,
        job_id: str,
        worker_id: str,
        now: datetime,
    ) -> bool:
        """Atomically release an owned lease on shutdown without overwriting newer claims."""
        base_where = (
            BackgroundJobModel.id == job_id,
            BackgroundJobModel.status == "running",
            BackgroundJobModel.lease_owner == worker_id,
        )
        async with self._session_factory() as session:
            cancel_stmt = (
                sa.update(BackgroundJobModel)
                .where(*base_where, BackgroundJobModel.cancel_requested.is_(True))
                .values(
                    status="cancelled",
                    finished_at=now,
                    lease_owner=None,
                    lease_expires_at=None,
                    updated_at=now,
                )
                .returning(BackgroundJobModel)
            )
            cancelled_row = (await session.execute(cancel_stmt)).scalar_one_or_none()
            if cancelled_row is not None:
                await _append_event_in_session(
                    session,
                    job_id=cancelled_row.id,
                    owner_user_id=cancelled_row.owner_user_id,
                    event_type="job.status",
                    payload={"status": "cancelled", "reason": "worker_shutdown"},
                    now=now,
                )
                await session.commit()
                return True

            requeue_stmt = (
                sa.update(BackgroundJobModel)
                .where(*base_where, BackgroundJobModel.cancel_requested.is_(False))
                .values(
                    status="queued",
                    attempt=sa.case(
                        (BackgroundJobModel.attempt > 0, BackgroundJobModel.attempt - 1),
                        else_=0,
                    ),
                    next_run_at=now,
                    lease_owner=None,
                    lease_expires_at=None,
                    updated_at=now,
                )
                .returning(BackgroundJobModel)
            )
            requeued_row = (await session.execute(requeue_stmt)).scalar_one_or_none()
            if requeued_row is not None:
                await _append_event_in_session(
                    session,
                    job_id=requeued_row.id,
                    owner_user_id=requeued_row.owner_user_id,
                    event_type="job.status",
                    payload={
                        "status": "queued",
                        "attempt": requeued_row.attempt,
                        "reason": "worker_shutdown",
                    },
                    now=now,
                )
                await session.commit()
                return True

            await session.rollback()
            return False

    async def is_cancel_requested(self, *, job_id: str) -> bool:
        stmt = sa.select(BackgroundJobModel.cancel_requested).where(BackgroundJobModel.id == job_id)
        async with self._session_factory() as session:
            value = (await session.execute(stmt)).scalar_one_or_none()
            return bool(value)

    async def request_cancel(
        self,
        *,
        owner_user_id: str,
        job_id: str,
        now: datetime,
    ) -> BackgroundJobRecord | None:
        """Atomically cancel queued job or flag running job with transactional event."""
        async with self._session_factory() as session:
            queued_stmt = (
                sa.update(BackgroundJobModel)
                .where(
                    BackgroundJobModel.id == job_id,
                    BackgroundJobModel.owner_user_id == owner_user_id,
                    BackgroundJobModel.status == "queued",
                )
                .values(
                    status="cancelled",
                    cancel_requested=True,
                    finished_at=now,
                    lease_owner=None,
                    lease_expires_at=None,
                    updated_at=now,
                )
                .returning(BackgroundJobModel)
            )
            queued_row = (await session.execute(queued_stmt)).scalar_one_or_none()
            if queued_row is not None:
                await _append_event_in_session(
                    session,
                    job_id=queued_row.id,
                    owner_user_id=queued_row.owner_user_id,
                    event_type="job.status",
                    payload={"status": "cancelled", "cancelRequested": True},
                    now=now,
                )
                record = _to_job_record(queued_row)
                await session.commit()
                return record

            running_stmt = (
                sa.update(BackgroundJobModel)
                .where(
                    BackgroundJobModel.id == job_id,
                    BackgroundJobModel.owner_user_id == owner_user_id,
                    BackgroundJobModel.status == "running",
                )
                .values(
                    cancel_requested=True,
                    updated_at=now,
                )
                .returning(BackgroundJobModel)
            )
            running_row = (await session.execute(running_stmt)).scalar_one_or_none()
            if running_row is not None:
                await _append_event_in_session(
                    session,
                    job_id=running_row.id,
                    owner_user_id=running_row.owner_user_id,
                    event_type="job.status",
                    payload={"status": "running", "cancelRequested": True},
                    now=now,
                )
                record = _to_job_record(running_row)
                await session.commit()
                return record

            existing_stmt = sa.select(BackgroundJobModel).where(
                BackgroundJobModel.id == job_id,
                BackgroundJobModel.owner_user_id == owner_user_id,
            )
            existing = (await session.execute(existing_stmt)).scalar_one_or_none()
            return _to_job_record(existing) if existing is not None else None

    async def mark_succeeded(
        self,
        *,
        job_id: str,
        worker_id: str,
        result: Mapping[str, Any] | None,
        now: datetime,
    ) -> BackgroundJobRecord | None:
        """Atomically mark job succeeded ONLY if owned, unexpired, and not cancel-requested."""
        result_dict = dict(result) if result is not None else None
        stmt = (
            sa.update(BackgroundJobModel)
            .where(
                BackgroundJobModel.id == job_id,
                BackgroundJobModel.status == "running",
                BackgroundJobModel.lease_owner == worker_id,
                BackgroundJobModel.cancel_requested.is_(False),
                BackgroundJobModel.lease_expires_at.is_not(None),
                BackgroundJobModel.lease_expires_at > now,
            )
            .values(
                status="succeeded",
                result_json=result_dict,
                error_message=None,
                lease_owner=None,
                lease_expires_at=None,
                finished_at=now,
                updated_at=now,
            )
            .returning(BackgroundJobModel)
        )
        async with self._session_factory() as session:
            updated_row = (await session.execute(stmt)).scalar_one_or_none()
            if updated_row is None:
                await session.rollback()
                return None
            await _append_event_in_session(
                session,
                job_id=updated_row.id,
                owner_user_id=updated_row.owner_user_id,
                event_type="job.complete",
                payload={"status": "succeeded", "result": result_dict or {}},
                now=now,
            )
            record = _to_job_record(updated_row)
            await session.commit()
            return record

    async def mark_cancelled(
        self,
        *,
        job_id: str,
        worker_id: str,
        now: datetime,
    ) -> BackgroundJobRecord | None:
        """Atomically mark an owned running job as cancelled with transactional event."""
        stmt = (
            sa.update(BackgroundJobModel)
            .where(
                BackgroundJobModel.id == job_id,
                BackgroundJobModel.status == "running",
                BackgroundJobModel.lease_owner == worker_id,
            )
            .values(
                status="cancelled",
                cancel_requested=True,
                lease_owner=None,
                lease_expires_at=None,
                finished_at=now,
                updated_at=now,
            )
            .returning(BackgroundJobModel)
        )
        async with self._session_factory() as session:
            updated_row = (await session.execute(stmt)).scalar_one_or_none()
            if updated_row is None:
                await session.rollback()
                return None
            await _append_event_in_session(
                session,
                job_id=updated_row.id,
                owner_user_id=updated_row.owner_user_id,
                event_type="job.status",
                payload={"status": "cancelled"},
                now=now,
            )
            record = _to_job_record(updated_row)
            await session.commit()
            return record

    async def mark_failed_or_retry(
        self,
        *,
        job_id: str,
        worker_id: str,
        error_message: str,
        retry_delay_seconds: float,
        now: datetime,
    ) -> BackgroundJobRecord | None:
        """Atomically transition failed job to cancelled, queued retry, or terminal failed."""
        clipped_error = error_message[:1000]
        base_where = (
            BackgroundJobModel.id == job_id,
            BackgroundJobModel.status == "running",
            BackgroundJobModel.lease_owner == worker_id,
        )
        async with self._session_factory() as session:
            # 1. Cancelled concurrently -> terminal cancelled (never queued + cancel_requested).
            cancel_stmt = (
                sa.update(BackgroundJobModel)
                .where(*base_where, BackgroundJobModel.cancel_requested.is_(True))
                .values(
                    status="cancelled",
                    error_message=clipped_error,
                    lease_owner=None,
                    lease_expires_at=None,
                    finished_at=now,
                    updated_at=now,
                )
                .returning(BackgroundJobModel)
            )
            cancelled_row = (await session.execute(cancel_stmt)).scalar_one_or_none()
            if cancelled_row is not None:
                await _append_event_in_session(
                    session,
                    job_id=cancelled_row.id,
                    owner_user_id=cancelled_row.owner_user_id,
                    event_type="job.status",
                    payload={"status": "cancelled", "error": clipped_error},
                    now=now,
                )
                record = _to_job_record(cancelled_row)
                await session.commit()
                return record

            # 2. Retryable while lease still valid and not cancelled -> requeue with backoff.
            retry_stmt = (
                sa.update(BackgroundJobModel)
                .where(
                    *base_where,
                    BackgroundJobModel.cancel_requested.is_(False),
                    BackgroundJobModel.attempt < BackgroundJobModel.max_attempts,
                    BackgroundJobModel.lease_expires_at.is_not(None),
                    BackgroundJobModel.lease_expires_at > now,
                )
                .values(
                    status="queued",
                    error_message=clipped_error,
                    lease_owner=None,
                    lease_expires_at=None,
                    next_run_at=now + timedelta(seconds=retry_delay_seconds),
                    updated_at=now,
                )
                .returning(BackgroundJobModel)
            )
            retried_row = (await session.execute(retry_stmt)).scalar_one_or_none()
            if retried_row is not None:
                await _append_event_in_session(
                    session,
                    job_id=retried_row.id,
                    owner_user_id=retried_row.owner_user_id,
                    event_type="job.status",
                    payload={
                        "status": "queued",
                        "attempt": retried_row.attempt,
                        "error": clipped_error,
                    },
                    now=now,
                )
                record = _to_job_record(retried_row)
                await session.commit()
                return record

            # 3. Exhausted attempts while lease still valid -> terminal failed + job.error event.
            fail_stmt = (
                sa.update(BackgroundJobModel)
                .where(
                    *base_where,
                    BackgroundJobModel.cancel_requested.is_(False),
                    BackgroundJobModel.attempt >= BackgroundJobModel.max_attempts,
                    BackgroundJobModel.lease_expires_at.is_not(None),
                    BackgroundJobModel.lease_expires_at > now,
                )
                .values(
                    status="failed",
                    error_message=clipped_error,
                    lease_owner=None,
                    lease_expires_at=None,
                    finished_at=now,
                    updated_at=now,
                )
                .returning(BackgroundJobModel)
            )
            failed_row = (await session.execute(fail_stmt)).scalar_one_or_none()
            if failed_row is not None:
                await _append_event_in_session(
                    session,
                    job_id=failed_row.id,
                    owner_user_id=failed_row.owner_user_id,
                    event_type="job.error",
                    payload={
                        "status": "failed",
                        "attempt": failed_row.attempt,
                        "error": clipped_error,
                    },
                    now=now,
                )
                record = _to_job_record(failed_row)
                await session.commit()
                return record

            await session.rollback()
            return None

    async def append_event(
        self,
        *,
        job_id: str,
        owner_user_id: str,
        event_type: str,
        payload: Mapping[str, Any],
        now: datetime,
    ) -> BackgroundJobEventRecord:
        for _ in range(5):
            async with self._session_factory() as session:
                try:
                    event_model = await _append_event_in_session(
                        session,
                        job_id=job_id,
                        owner_user_id=owner_user_id,
                        event_type=event_type,
                        payload=payload,
                        now=now,
                    )
                    await session.commit()
                    return _to_event_record(event_model)
                except IntegrityError:
                    await session.rollback()
        raise RuntimeError(
            f"Failed to append event for job {job_id} after sequence conflict retries."
        )

    async def list_events(
        self,
        *,
        owner_user_id: str,
        job_id: str,
        after_sequence: int = 0,
        limit: int = 500,
    ) -> list[BackgroundJobEventRecord]:
        stmt = (
            sa.select(BackgroundJobEventModel)
            .where(
                BackgroundJobEventModel.job_id == job_id,
                BackgroundJobEventModel.owner_user_id == owner_user_id,
                BackgroundJobEventModel.sequence > after_sequence,
            )
            .order_by(BackgroundJobEventModel.sequence.asc())
            .limit(limit)
        )
        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).scalars().all()
            return [_to_event_record(item) for item in rows]


async def _append_event_in_session(
    session: AsyncSession,
    *,
    job_id: str,
    owner_user_id: str,
    event_type: str,
    payload: Mapping[str, Any],
    now: datetime,
) -> BackgroundJobEventModel:
    max_seq_stmt = sa.select(
        sa.func.coalesce(sa.func.max(BackgroundJobEventModel.sequence), 0)
    ).where(BackgroundJobEventModel.job_id == job_id)
    next_seq = int((await session.execute(max_seq_stmt)).scalar_one()) + 1
    model = BackgroundJobEventModel(
        id=f"evt_{uuid4().hex}",
        job_id=job_id,
        owner_user_id=owner_user_id,
        sequence=next_seq,
        event_type=event_type,
        payload_json=dict(payload),
        created_at=now,
    )
    session.add(model)
    await session.flush()
    return model


def _to_job_record(model: BackgroundJobModel) -> BackgroundJobRecord:
    status_str = model.status
    if status_str not in {"queued", "running", "succeeded", "failed", "cancelled"}:
        status_str = "failed"
    return BackgroundJobRecord(
        id=model.id,
        owner_user_id=model.owner_user_id,
        job_type=model.job_type,
        resource_id=model.resource_id,
        status=status_str,  # type: ignore[arg-type]
        attempt=model.attempt,
        max_attempts=model.max_attempts,
        lease_owner=model.lease_owner,
        lease_expires_at=optional_utc(model.lease_expires_at),
        next_run_at=optional_utc(model.next_run_at),
        cancel_requested=bool(model.cancel_requested),
        request_id=model.request_id,
        payload=dict(model.payload_json),
        result=dict(model.result_json) if model.result_json is not None else None,
        error_message=model.error_message,
        created_at=ensure_utc(model.created_at),
        updated_at=ensure_utc(model.updated_at),
        started_at=optional_utc(model.started_at),
        finished_at=optional_utc(model.finished_at),
    )


def _to_event_record(model: BackgroundJobEventModel) -> BackgroundJobEventRecord:
    return BackgroundJobEventRecord(
        id=model.id,
        job_id=model.job_id,
        owner_user_id=model.owner_user_id,
        sequence=model.sequence,
        event_type=model.event_type,
        payload=dict(model.payload_json),
        created_at=ensure_utc(model.created_at),
    )
