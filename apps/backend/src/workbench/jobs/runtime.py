"""Resilient durable background job runtime with lease-loss cancel and lossless SSE pub/sub."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Coroutine, Mapping
from contextlib import suppress
from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from workbench.config import JobsSettings
from workbench.jobs.repository import (
    TERMINAL_JOB_STATUSES,
    BackgroundJobEventRecord,
    BackgroundJobRecord,
    BackgroundJobRepository,
)
from workbench.observability import (
    LOGGER_NAME,
    emit_event,
    get_request_id,
    redact_text,
    reset_request_id,
    set_request_id,
)
from workbench.storage.models import utc_now

logger = logging.getLogger(LOGGER_NAME)
EVENT_PAGE_SIZE = 500


class JobCancelledError(RuntimeError):
    """Raised when a running job observes a cancellation request."""


class LeaseLostError(RuntimeError):
    """Raised when a worker loses its active job lease during execution."""


class JobContext:
    """Execution context handed to background job handlers."""

    def __init__(
        self,
        *,
        job: BackgroundJobRecord,
        runtime: BackgroundJobRuntime,
    ) -> None:
        self.job = job
        self._runtime = runtime

    async def emit(self, event_type: str, payload: Mapping[str, Any]) -> BackgroundJobEventRecord:
        return await self._runtime.publish_event(
            job_id=self.job.id,
            owner_user_id=self.job.owner_user_id,
            event_type=event_type,
            payload=payload,
        )

    async def is_cancelled(self) -> bool:
        return await self._runtime.repository.is_cancel_requested(job_id=self.job.id)

    async def raise_if_cancelled(self) -> None:
        if await self.is_cancelled():
            raise JobCancelledError(f"Job {self.job.id} was cancelled.")


JobHandler = Callable[[JobContext], Coroutine[Any, Any, Mapping[str, Any] | None]]


class BackgroundJobRuntime:
    """Worker pool + lease sweeper + lossless in-process event broadcaster over durable SQL."""

    def __init__(
        self,
        repository: BackgroundJobRepository,
        *,
        settings: JobsSettings,
        clock: Callable[[], datetime] = utc_now,
        lease_sweep_interval_seconds: float | None = None,
        retry_base_delay_seconds: float = 1.0,
    ) -> None:
        self.repository = repository
        self._settings = settings
        self._clock = clock
        self._lease_sweep_interval = (
            lease_sweep_interval_seconds
            if lease_sweep_interval_seconds is not None
            else max(settings.lease_seconds / 2.0, 1.0)
        )
        self._retry_base_delay = retry_base_delay_seconds

        self._handlers: dict[str, JobHandler] = {}
        self._workers: list[asyncio.Task[None]] = []
        self._sweeper_task: asyncio.Task[None] | None = None
        self._active_leases: dict[str, str] = {}
        self._stop_event = asyncio.Event()
        self._wakeup_event = asyncio.Event()
        self._job_conditions: dict[str, asyncio.Condition] = {}
        self._condition_waiters: dict[str, int] = {}
        self._job_notify_versions: dict[str, int] = {}
        self._started = False

    def register(self, job_type: str, handler: JobHandler) -> None:
        self._handlers[job_type] = handler

    @property
    def is_running(self) -> bool:
        return self._started and any(not worker.done() for worker in self._workers)

    async def start(self) -> None:
        if self._started:
            return
        self._stop_event.clear()
        self._wakeup_event.set()
        self._started = True
        self._workers = [
            asyncio.create_task(
                self._worker_loop(f"worker-{idx}-{uuid4().hex[:6]}"),
                name=f"workbench-job-worker-{idx}",
            )
            for idx in range(self._settings.concurrency)
        ]
        self._sweeper_task = asyncio.create_task(
            self._lease_sweeper_loop(),
            name="workbench-job-lease-sweeper",
        )

    async def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        self._stop_event.set()
        self._wakeup_event.set()
        await self._notify_all_subscribers()

        tasks = list(self._workers)
        if self._sweeper_task is not None:
            tasks.append(self._sweeper_task)

        interrupted_leases: list[tuple[str, str]] = []
        if tasks:
            _done, pending = await asyncio.wait(
                tasks,
                timeout=self._settings.shutdown_grace_seconds,
            )
            if pending:
                interrupted_leases = list(self._active_leases.items())
                for task in pending:
                    task.cancel()
            for task in tasks:
                with suppress(asyncio.CancelledError):
                    await task

        # Release active leases held by interrupted workers for fast recovery after restart.
        now = self._clock()
        for job_id, lease_token in interrupted_leases:
            with suppress(Exception):
                released = await self.repository.release_lease(
                    job_id=job_id,
                    worker_id=lease_token,
                    now=now,
                )
                if released:
                    await self.notify_job_subscribers(job_id)
        self._active_leases.clear()
        self._workers.clear()
        self._sweeper_task = None

    async def enqueue(
        self,
        *,
        owner_user_id: str,
        job_type: str,
        resource_id: str,
        payload: Mapping[str, Any] | None = None,
        max_attempts: int | None = None,
        request_id: str | None = None,
        session: AsyncSession | None = None,
    ) -> BackgroundJobRecord:
        effective_request_id = request_id if request_id is not None else get_request_id()
        record = await self.repository.enqueue(
            job_id=f"job_{uuid4().hex}",
            owner_user_id=owner_user_id,
            job_type=job_type,
            resource_id=resource_id,
            payload=payload or {},
            max_attempts=max_attempts or self._settings.default_max_attempts,
            request_id=effective_request_id,
            now=self._clock(),
            session=session,
        )
        if session is None:
            await self.notify_job_subscribers(record.id)
            self.notify_new_work()
        return record

    def notify_new_work(self) -> None:
        self._wakeup_event.set()

    async def notify_job_subscribers(self, job_id: str) -> None:
        """Bump monotonic version and wake any subscribers waiting on job_id."""
        self._job_notify_versions[job_id] = self._job_notify_versions.get(job_id, 0) + 1
        condition = self._job_conditions.get(job_id)
        if condition is not None:
            async with condition:
                condition.notify_all()

    async def cancel(self, *, owner_user_id: str, job_id: str) -> BackgroundJobRecord | None:
        updated = await self.repository.request_cancel(
            owner_user_id=owner_user_id,
            job_id=job_id,
            now=self._clock(),
        )
        if updated is not None:
            await self.notify_job_subscribers(job_id)
        return updated

    async def retry(self, *, owner_user_id: str, job_id: str) -> BackgroundJobRecord | None:
        """Create a fresh job attempt preserving the original failed/cancelled job's audit trail."""
        existing = await self.repository.get(owner_user_id=owner_user_id, job_id=job_id)
        if existing is None:
            return None
        if existing.status not in {"failed", "cancelled"}:
            return None
        return await self.enqueue(
            owner_user_id=owner_user_id,
            job_type=existing.job_type,
            resource_id=existing.resource_id,
            payload=existing.payload,
            max_attempts=existing.max_attempts,
        )

    async def publish_event(
        self,
        *,
        job_id: str,
        owner_user_id: str,
        event_type: str,
        payload: Mapping[str, Any],
    ) -> BackgroundJobEventRecord:
        event = await self.repository.append_event(
            job_id=job_id,
            owner_user_id=owner_user_id,
            event_type=event_type,
            payload=payload,
            now=self._clock(),
        )
        await self.notify_job_subscribers(job_id)
        return event

    async def subscribe_events(
        self,
        *,
        owner_user_id: str,
        job_id: str,
        after_sequence: int = 0,
        heartbeat_seconds: float = 15.0,
    ) -> AsyncIterator[BackgroundJobEventRecord | None]:
        """Yield persisted events after after_sequence with full page drain and no lost wakeups."""
        cursor = after_sequence
        condition = self._job_conditions.setdefault(job_id, asyncio.Condition())
        self._condition_waiters[job_id] = self._condition_waiters.get(job_id, 0) + 1

        try:
            while True:
                observed_version = self._job_notify_versions.get(job_id, 0)

                # Drain ALL currently persisted pages before checking terminal status or sleeping.
                while True:
                    page = await self.repository.list_events(
                        owner_user_id=owner_user_id,
                        job_id=job_id,
                        after_sequence=cursor,
                        limit=EVENT_PAGE_SIZE,
                    )
                    for event in page:
                        cursor = event.sequence
                        yield event
                    if len(page) < EVENT_PAGE_SIZE:
                        break

                job = await self.repository.get(owner_user_id=owner_user_id, job_id=job_id)
                if job is None:
                    return
                if job.status in TERMINAL_JOB_STATUSES:
                    # Exhaustively drain any remaining pages written right up to terminal commit.
                    while True:
                        trailing = await self.repository.list_events(
                            owner_user_id=owner_user_id,
                            job_id=job_id,
                            after_sequence=cursor,
                            limit=EVENT_PAGE_SIZE,
                        )
                        if not trailing:
                            return
                        for event in trailing:
                            cursor = event.sequence
                            yield event
                        if len(trailing) < EVENT_PAGE_SIZE:
                            return

                async with condition:
                    if self._job_notify_versions.get(job_id, 0) != observed_version:
                        continue
                    try:
                        await asyncio.wait_for(condition.wait(), timeout=heartbeat_seconds)
                    except asyncio.TimeoutError:
                        yield None
        finally:
            remaining = self._condition_waiters.get(job_id, 1) - 1
            if remaining <= 0:
                self._condition_waiters.pop(job_id, None)
                self._job_conditions.pop(job_id, None)
                self._job_notify_versions.pop(job_id, None)
            else:
                self._condition_waiters[job_id] = remaining

    async def _worker_loop(self, worker_id: str) -> None:
        consecutive_errors = 0
        while not self._stop_event.is_set():
            try:
                job = await self.repository.claim_next(
                    worker_id=worker_id,
                    lease_seconds=self._settings.lease_seconds,
                    now=self._clock(),
                )
                consecutive_errors = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                consecutive_errors += 1
                backoff = min(0.2 * (2 ** min(consecutive_errors - 1, 5)), 5.0)
                emit_event(
                    logger,
                    "job.worker_error",
                    workerId=worker_id,
                    error=redact_text(str(exc)),
                    backoffSeconds=backoff,
                )
                await _wait_or_stop(self._stop_event, backoff)
                continue

            if job is None:
                self._wakeup_event.clear()
                await _wait_wakeup_or_timeout(
                    self._wakeup_event,
                    self._stop_event,
                    self._settings.idle_poll_seconds,
                )
                continue

            try:
                await self._execute_job(job)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                consecutive_errors += 1
                backoff = min(0.2 * (2 ** min(consecutive_errors - 1, 5)), 5.0)
                emit_event(
                    logger,
                    "job.worker_execute_error",
                    workerId=worker_id,
                    jobId=job.id,
                    error=redact_text(str(exc)),
                    backoffSeconds=backoff,
                )
                await _wait_or_stop(self._stop_event, backoff)

    async def _lease_sweeper_loop(self) -> None:
        while not self._stop_event.is_set():
            await _wait_or_stop(self._stop_event, self._lease_sweep_interval)
            if self._stop_event.is_set():
                break
            try:
                affected_ids: list[str] = []
                requeued, failed = await self.repository.reclaim_expired_leases(
                    now=self._clock(),
                    affected_job_ids_out=affected_ids,
                )
                for job_id in affected_ids:
                    await self.notify_job_subscribers(job_id)
                if requeued > 0:
                    self._wakeup_event.set()
                if requeued > 0 or failed > 0:
                    emit_event(
                        logger,
                        "job.lease_reclaim",
                        requeued=requeued,
                        failed=failed,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                emit_event(
                    logger,
                    "job.lease_sweeper_error",
                    error=redact_text(str(exc)),
                )

    async def _execute_job(self, job: BackgroundJobRecord) -> None:
        lease_token = job.lease_owner
        if not lease_token:
            return
        token = set_request_id(job.request_id)
        self._active_leases[job.id] = lease_token
        lease_lost = asyncio.Event()

        try:
            # Notify subscribers that claim_next atomically committed running status + event.
            await self.notify_job_subscribers(job.id)

            handler = self._handlers.get(job.job_type)
            if handler is None:
                error_msg = f"No handler registered for job type '{job.job_type}'."
                updated = await self.repository.mark_failed_or_retry(
                    job_id=job.id,
                    worker_id=lease_token,
                    error_message=error_msg,
                    retry_delay_seconds=0.0,
                    now=self._clock(),
                )
                if updated is not None:
                    await self.notify_job_subscribers(job.id)
                    if updated.status == "queued":
                        self._wakeup_event.set()
                return

            context = JobContext(job=job, runtime=self)
            handler_task = asyncio.create_task(handler(context))
            heartbeat_task = asyncio.create_task(
                self._heartbeat_loop(
                    job_id=job.id,
                    lease_token=lease_token,
                    handler_task=handler_task,
                    lease_lost=lease_lost,
                )
            )

            try:
                result = await handler_task
            except asyncio.CancelledError:
                if lease_lost.is_set():
                    emit_event(logger, "job.lease_lost", jobId=job.id, leaseToken=lease_token)
                    return
                raise
            except JobCancelledError:
                updated = await self.repository.mark_cancelled(
                    job_id=job.id,
                    worker_id=lease_token,
                    now=self._clock(),
                )
                if updated is not None:
                    await self.notify_job_subscribers(job.id)
                return
            except Exception as exc:
                safe_msg = redact_text(str(exc))[:1000] or exc.__class__.__name__
                delay = self._retry_base_delay * (2 ** max(job.attempt - 1, 0))
                updated = await self.repository.mark_failed_or_retry(
                    job_id=job.id,
                    worker_id=lease_token,
                    error_message=safe_msg,
                    retry_delay_seconds=delay,
                    now=self._clock(),
                )
                if updated is not None:
                    await self.notify_job_subscribers(job.id)
                    if updated.status == "queued":
                        self._wakeup_event.set()
                return
            finally:
                heartbeat_task.cancel()
                with suppress(asyncio.CancelledError):
                    await heartbeat_task

            if lease_lost.is_set():
                return

            updated = await self.repository.mark_succeeded(
                job_id=job.id,
                worker_id=lease_token,
                result=result,
                now=self._clock(),
            )
            if updated is not None:
                await self.notify_job_subscribers(job.id)
                return

            # If mark_succeeded failed due to concurrent cancellation while still owning lease:
            if await self.repository.is_cancel_requested(job_id=job.id):
                cancelled = await self.repository.mark_cancelled(
                    job_id=job.id,
                    worker_id=lease_token,
                    now=self._clock(),
                )
                if cancelled is not None:
                    await self.notify_job_subscribers(job.id)
        finally:
            self._active_leases.pop(job.id, None)
            reset_request_id(token)

    async def _heartbeat_loop(
        self,
        *,
        job_id: str,
        lease_token: str,
        handler_task: asyncio.Task[Any],
        lease_lost: asyncio.Event,
    ) -> None:
        interval = max(self._settings.lease_seconds / 3.0, 0.25)
        while not handler_task.done():
            await asyncio.sleep(interval)
            if handler_task.done():
                return
            try:
                renewed = await self.repository.renew_lease(
                    job_id=job_id,
                    worker_id=lease_token,
                    lease_seconds=self._settings.lease_seconds,
                    now=self._clock(),
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                emit_event(
                    logger,
                    "job.heartbeat_error",
                    jobId=job_id,
                    leaseToken=lease_token,
                    error=redact_text(str(exc)),
                )
                renewed = False

            if not renewed:
                lease_lost.set()
                handler_task.cancel()
                return

    async def _notify_all_subscribers(self) -> None:
        for job_id in list(self._job_conditions.keys()):
            await self.notify_job_subscribers(job_id)


async def _wait_or_stop(stop_event: asyncio.Event, timeout: float) -> None:
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        return


async def _wait_wakeup_or_timeout(
    wakeup_event: asyncio.Event,
    stop_event: asyncio.Event,
    timeout: float,
) -> None:
    if stop_event.is_set() or wakeup_event.is_set():
        return
    wakeup_task = asyncio.create_task(wakeup_event.wait())
    stop_task = asyncio.create_task(stop_event.wait())
    try:
        await asyncio.wait(
            [wakeup_task, stop_task],
            timeout=timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )
    finally:
        for task in (wakeup_task, stop_task):
            if not task.done():
                task.cancel()
            with suppress(asyncio.CancelledError):
                await task
