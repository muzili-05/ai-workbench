"""Tests for Durable Job Runtime resilience, lease fencing, retries, shutdown, and SSE resume."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from httpx import AsyncClient

from tests.conftest import MutableClock, make_test_config
from workbench.api.container import AppContainer, build_app_container
from workbench.jobs.runtime import BackgroundJobRuntime, JobContext
from workbench.observability import get_request_id


async def _register_user(client: AsyncClient, email: str) -> tuple[str, str]:
    resp = await client.post(
        "/auth/register",
        json={"email": email, "password": "strongpassword123", "displayName": email.split("@")[0]},
    )
    assert resp.status_code == 201
    data = resp.json()["data"]
    return data["user"]["id"], data["accessToken"]


async def _wait_for_status(
    container: AppContainer,
    *,
    owner_user_id: str,
    job_id: str,
    expected: set[str],
    timeout: float = 5.0,
) -> Any:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        job = await container.job_repository.get(owner_user_id=owner_user_id, job_id=job_id)
        if job is not None and job.status in expected:
            return job
        await asyncio.sleep(0.03)
    raise AssertionError(f"Job {job_id} did not reach {expected} within {timeout}s")


async def test_job_execution_request_id_propagation_and_resumable_sse(
    container: AppContainer,
    client: AsyncClient,
) -> None:
    user_a, token_a = await _register_user(client, "job-a@example.com")
    _user_b, token_b = await _register_user(client, "job-b@example.com")
    observed_request_ids: list[str | None] = []

    async def sample_handler(ctx: JobContext) -> Mapping[str, Any]:
        observed_request_ids.append(get_request_id())
        await ctx.emit("job.progress", {"step": 1, "message": "parsing"})
        await ctx.emit("job.progress", {"step": 2, "message": "done"})
        return {"itemsProcessed": 2}

    container.job_runtime.register("sample_task", sample_handler)

    job = await container.job_runtime.enqueue(
        owner_user_id=user_a,
        job_type="sample_task",
        resource_id="res_1",
        payload={"source": "unit-test"},
        request_id="req_trace_job_42",
    )

    finished = await _wait_for_status(
        container,
        owner_user_id=user_a,
        job_id=job.id,
        expected={"succeeded"},
    )
    assert finished.result == {"itemsProcessed": 2}
    assert observed_request_ids == ["req_trace_job_42"]

    # Owner pagination list works; other user cannot access job or stream.
    list_a = await client.get(
        "/jobs?limit=10&offset=0",
        headers={"Authorization": f"Bearer {token_a}"},
    )
    assert list_a.status_code == 200
    assert list_a.json()["data"]["total"] == 1

    get_b = await client.get(f"/jobs/{job.id}", headers={"Authorization": f"Bearer {token_b}"})
    assert get_b.status_code == 404

    # Full SSE replay from sequence 0.
    sse_full = await client.get(
        f"/jobs/{job.id}:stream",
        headers={"Authorization": f"Bearer {token_a}"},
    )
    assert sse_full.status_code == 200
    frames_full = _parse_sse_data(sse_full.text)
    sequences_full = [frame["sequence"] for frame in frames_full]
    assert sequences_full == [1, 2, 3, 4, 5]
    assert frames_full[-1]["type"] == "job.complete"

    # Resume with Last-Event-ID: 3 -> yields only sequences 4 and 5!
    sse_resumed = await client.get(
        f"/jobs/{job.id}:stream",
        headers={"Authorization": f"Bearer {token_a}", "Last-Event-ID": "3"},
    )
    assert sse_resumed.status_code == 200
    frames_resumed = _parse_sse_data(sse_resumed.text)
    assert [frame["sequence"] for frame in frames_resumed] == [4, 5]


async def test_job_retry_redacts_secrets_and_manual_retry_creates_fresh_job(
    container: AppContainer,
    client: AsyncClient,
) -> None:
    user_id, token = await _register_user(client, "retry@example.com")

    async def always_fail(_ctx: JobContext) -> Mapping[str, Any]:
        raise RuntimeError("Upstream failed with key sk-secret-leak-9876543210abcd")

    container.job_runtime.register("failing_task", always_fail)

    job = await container.job_runtime.enqueue(
        owner_user_id=user_id,
        job_type="failing_task",
        resource_id="res_fail",
        max_attempts=1,
    )
    failed = await _wait_for_status(
        container, owner_user_id=user_id, job_id=job.id, expected={"failed"}
    )
    assert failed.error_message is not None
    assert "sk-secret-leak" not in failed.error_message
    assert "[REDACTED_API_KEY]" in failed.error_message

    # Retrying creates a brand new job ID preserving original history.
    retry_resp = await client.post(
        f"/jobs/{job.id}:retry",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert retry_resp.status_code == 201
    new_job_id = retry_resp.json()["data"]["id"]
    assert new_job_id != job.id


async def test_worker_survives_transient_db_errors_and_cancels_on_lease_loss(
    migrated_db_path: Path,
    clock: MutableClock,
) -> None:
    db_url = f"sqlite+aiosqlite:///{migrated_db_path.as_posix()}"
    cfg = make_test_config(db_url, lease_seconds=2, idle_poll_seconds=0.2)
    built = build_app_container(config=cfg, clock=clock)
    issued = await built.auth_service.register(
        email="resilience@example.com",
        password="strongpassword123",
        display_name="Resilience",
    )

    # 1. Inject transient claim_next error to verify worker does NOT die.
    real_claim = built.job_repository.claim_next
    transient_failures = {"remaining": 2}

    async def flaky_claim(*args: Any, **kwargs: Any) -> Any:
        if transient_failures["remaining"] > 0:
            transient_failures["remaining"] -= 1
            raise RuntimeError("simulated sqlite busy lock")
        return await real_claim(*args, **kwargs)

    built.job_repository.claim_next = flaky_claim  # type: ignore[method-assign]

    done_flag = asyncio.Event()

    async def fast_handler(_ctx: JobContext) -> Mapping[str, Any]:
        done_flag.set()
        return {"ok": True}

    built.job_runtime.register("flaky_ok", fast_handler)
    await built.startup()
    try:
        job = await built.job_runtime.enqueue(
            owner_user_id=issued.user.id,
            job_type="flaky_ok",
            resource_id="res_ok",
        )
        await asyncio.wait_for(done_flag.wait(), timeout=4.0)
        finished = await _wait_for_status(
            built, owner_user_id=issued.user.id, job_id=job.id, expected={"succeeded"}
        )
        assert finished.status == "succeeded"

        # 2. Simulate lease loss during heartbeat -> handler MUST be cancelled immediately.
        cancelled_observed = asyncio.Event()
        completed_despite_loss = False

        async def slow_handler(_ctx: JobContext) -> Mapping[str, Any]:
            nonlocal completed_despite_loss
            try:
                await asyncio.sleep(5.0)
                completed_despite_loss = True
                return {"shouldNotHappen": True}
            except asyncio.CancelledError:
                cancelled_observed.set()
                raise

        async def always_lose_lease(*_args: Any, **_kwargs: Any) -> bool:
            return False

        built.job_repository.renew_lease = always_lose_lease  # type: ignore[method-assign]
        built.job_runtime.register("lease_loss_task", slow_handler)

        await built.job_runtime.enqueue(
            owner_user_id=issued.user.id,
            job_type="lease_loss_task",
            resource_id="res_loss",
        )
        await asyncio.wait_for(cancelled_observed.wait(), timeout=3.0)
        assert completed_despite_loss is False
    finally:
        await built.shutdown()


async def test_expired_lease_reclaim_respects_max_attempts_and_graceful_stop_releases_lease(
    migrated_db_path: Path,
    clock: MutableClock,
) -> None:
    db_url = f"sqlite+aiosqlite:///{migrated_db_path.as_posix()}"
    cfg = make_test_config(db_url, lease_seconds=5, idle_poll_seconds=0.2)
    built = build_app_container(config=cfg, clock=clock)
    issued = await built.auth_service.register(
        email="lease@example.com",
        password="strongpassword123",
        display_name="Lease User",
    )

    try:
        # Job at max_attempts=1 must fail on lease expiry instead of infinite requeue.
        job = await built.job_runtime.enqueue(
            owner_user_id=issued.user.id,
            job_type="noop",
            resource_id="res_expire",
            max_attempts=1,
        )
        claimed = await built.job_repository.claim_next(
            worker_id="dead-worker",
            lease_seconds=5,
            now=clock(),
        )
        assert claimed is not None
        assert claimed.attempt == 1

        clock.advance(seconds=10)
        requeued, failed = await built.job_repository.reclaim_expired_leases(now=clock())
        assert requeued == 0
        assert failed == 1
        after = await built.job_repository.get(owner_user_id=issued.user.id, job_id=job.id)
        assert after is not None
        assert after.status == "failed"

        # Graceful shutdown releases an in-flight lease back to queued without burning an attempt.
        started = asyncio.Event()

        async def blocking_handler(_ctx: JobContext) -> Mapping[str, Any]:
            started.set()
            await asyncio.sleep(30.0)
            return {}

        runtime = BackgroundJobRuntime(
            built.job_repository,
            settings=make_test_config(db_url).jobs,
            clock=clock,
        )
        runtime.register("blocking", blocking_handler)
        await runtime.start()
        job2 = await runtime.enqueue(
            owner_user_id=issued.user.id,
            job_type="blocking",
            resource_id="res_stop",
            max_attempts=2,
        )
        await asyncio.wait_for(started.wait(), timeout=3.0)
        await runtime.stop()

        after_stop = await built.job_repository.get(owner_user_id=issued.user.id, job_id=job2.id)
        assert after_stop is not None
        assert after_stop.status == "queued"
        assert after_stop.attempt == 0
        assert after_stop.lease_owner is None
    finally:
        await built.shutdown()


def _parse_sse_data(raw: str) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    for block in raw.strip().split("\n\n"):
        for line in block.splitlines():
            if line.startswith("data: "):
                frames.append(json.loads(line.removeprefix("data: ")))
    return frames
