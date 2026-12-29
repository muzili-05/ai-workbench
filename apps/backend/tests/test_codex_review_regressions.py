"""Regression tests reproducing and verifying every P0/P1 finding from Codex peer review."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import sqlalchemy as sa
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from httpx import ASGITransport, AsyncClient

from tests.conftest import (
    REPO_ROOT,
    MutableClock,
    make_test_config,
    run_alembic_upgrade,
)
from workbench.api.app import create_app
from workbench.api.container import AppContainer, build_app_container
from workbench.api.rate_limit import SlidingWindowRateLimiter
from workbench.documents.service import JOB_TYPE_DOCUMENT_CLEANUP_VECTORS
from workbench.errors import ERROR_CATALOG, AppError
from workbench.jobs.runtime import JobContext
from workbench.retrieval.vector_store import InMemoryVectorStore, VectorChunkRecord
from workbench.storage.models import Base


async def _register_user(client: AsyncClient, email: str) -> tuple[str, str]:
    resp = await client.post(
        "/auth/register",
        json={"email": email, "password": "StrongPassword123!", "displayName": "Tester"},
    )
    assert resp.status_code == 201
    data = resp.json()["data"]
    return data["user"]["id"], data["accessToken"]


async def test_p0_1_expired_lease_cannot_renew_and_cancel_blocks_mark_succeeded(
    migrated_db_path: Path,
    clock: MutableClock,
) -> None:
    db_url = f"sqlite+aiosqlite:///{migrated_db_path.as_posix()}"
    built = build_app_container(config=make_test_config(db_url, lease_seconds=5), clock=clock)
    issued = await built.auth_service.register(
        email="lease-fence@example.com",
        password="StrongPassword123!",
        display_name="Lease Fence",
    )
    try:
        # 1. Expired lease MUST NOT renew.
        job = await built.job_runtime.enqueue(
            owner_user_id=issued.user.id,
            job_type="noop",
            resource_id="res_1",
            max_attempts=2,
        )
        claimed = await built.job_repository.claim_next(
            worker_id="worker-a",
            lease_seconds=5,
            now=clock(),
        )
        assert claimed is not None
        assert claimed.lease_owner is not None
        first_token = claimed.lease_owner

        clock.advance(seconds=6)
        renewed_after_expiry = await built.job_repository.renew_lease(
            job_id=job.id,
            worker_id=first_token,
            lease_seconds=5,
            now=clock(),
        )
        assert renewed_after_expiry is False

        # Expired lease also cannot mark_succeeded.
        expired_complete = await built.job_repository.mark_succeeded(
            job_id=job.id,
            worker_id=first_token,
            result={"stale": True},
            now=clock(),
        )
        assert expired_complete is None

        # Reclaim & re-claim yields a distinct fencing token so old token can never touch new run.
        requeued, failed = await built.job_repository.reclaim_expired_leases(now=clock())
        assert (requeued, failed) == (1, 0)
        reclaimed = await built.job_repository.claim_next(
            worker_id="worker-a",
            lease_seconds=5,
            now=clock(),
        )
        assert reclaimed is not None
        assert reclaimed.lease_owner is not None
        assert reclaimed.lease_owner != first_token

        # 2. Concurrent cancel before mark_succeeded MUST reject succeeded and allow clean cancel.
        cancelled_req = await built.job_repository.request_cancel(
            owner_user_id=issued.user.id,
            job_id=job.id,
            now=clock(),
        )
        assert cancelled_req is not None
        assert cancelled_req.cancel_requested is True

        blocked_success = await built.job_repository.mark_succeeded(
            job_id=job.id,
            worker_id=reclaimed.lease_owner,
            result={"shouldNotPersist": True},
            now=clock(),
        )
        assert blocked_success is None

        current = await built.job_repository.get(owner_user_id=issued.user.id, job_id=job.id)
        assert current is not None
        assert current.status == "running"

        # mark_failed_or_retry on cancel_requested job transitions to cancelled, NEVER queued.
        cancelled_final = await built.job_repository.mark_failed_or_retry(
            job_id=job.id,
            worker_id=reclaimed.lease_owner,
            error_message="aborted",
            retry_delay_seconds=1.0,
            now=clock(),
        )
        assert cancelled_final is not None
        assert cancelled_final.status == "cancelled"
        assert cancelled_final.cancel_requested is True
    finally:
        await built.shutdown()


async def test_p0_2_transactional_terminal_events_and_over_1000_event_sse_drain(
    migrated_db_path: Path,
    clock: MutableClock,
) -> None:
    db_url = f"sqlite+aiosqlite:///{migrated_db_path.as_posix()}"
    built = build_app_container(config=make_test_config(db_url, lease_seconds=10), clock=clock)
    issued = await built.auth_service.register(
        email="sse-drain@example.com",
        password="StrongPassword123!",
        display_name="SSE Drain",
    )
    try:
        # 1. Lease-expiry terminal failure MUST emit job.error atomically.
        exp_job = await built.job_runtime.enqueue(
            owner_user_id=issued.user.id,
            job_type="noop",
            resource_id="res_exp",
            max_attempts=1,
        )
        claimed_exp = await built.job_repository.claim_next(
            worker_id="w-exp",
            lease_seconds=5,
            now=clock(),
        )
        assert claimed_exp is not None
        clock.advance(seconds=10)
        requeued, failed = await built.job_repository.reclaim_expired_leases(now=clock())
        assert (requeued, failed) == (0, 1)

        exp_events = [
            ev
            async for ev in built.job_runtime.subscribe_events(
                owner_user_id=issued.user.id,
                job_id=exp_job.id,
            )
            if ev is not None
        ]
        assert [ev.event_type for ev in exp_events] == ["job.status", "job.status", "job.error"]

        # 2. 1,001 progress events + queued + running + complete = 1,004 events replayed losslessly.
        big_job = await built.job_runtime.enqueue(
            owner_user_id=issued.user.id,
            job_type="bulk",
            resource_id="res_big",
            max_attempts=1,
        )
        claimed_big = await built.job_repository.claim_next(
            worker_id="w-big",
            lease_seconds=30,
            now=clock(),
        )
        assert claimed_big is not None
        assert claimed_big.lease_owner is not None

        # Bulk-insert 1,001 progress events directly to keep test fast while exercising pagination.
        async with built.session_factory() as session:
            from workbench.storage.models import BackgroundJobEventModel

            session.add_all(
                [
                    BackgroundJobEventModel(
                        id=f"evt_bulk_{idx}",
                        job_id=big_job.id,
                        owner_user_id=issued.user.id,
                        sequence=2 + idx,
                        event_type="job.progress",
                        payload_json={"step": idx},
                        created_at=clock(),
                    )
                    for idx in range(1, 1002)
                ]
            )
            await session.commit()

        done = await built.job_repository.mark_succeeded(
            job_id=big_job.id,
            worker_id=claimed_big.lease_owner,
            result={"count": 1001},
            now=clock(),
        )
        assert done is not None

        replayed = [
            ev
            async for ev in built.job_runtime.subscribe_events(
                owner_user_id=issued.user.id,
                job_id=big_job.id,
            )
            if ev is not None
        ]
        assert len(replayed) == 1004
        assert replayed[0].sequence == 1
        assert replayed[-1].sequence == 1004
        assert replayed[-1].event_type == "job.complete"
    finally:
        await built.shutdown()


async def test_p0_3_stale_vector_cleanup_retry_never_deletes_newer_active_version(
    container: AppContainer,
    client: AsyncClient,
    vector_store: InMemoryVectorStore,
) -> None:
    user_id, token = await _register_user(client, "version-fence@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    kb_id = (await client.get("/knowledge-bases", headers=headers)).json()["data"]["items"][0]["id"]
    upload = await client.post(
        f"/knowledge-bases/{kb_id}/documents",
        headers=headers,
        files={
            "file": ("doc.md", b"# Architecture\n\nVersioned vector safety test.", "text/markdown")
        },
    )
    assert upload.status_code == 201
    doc_id = upload.json()["data"]["document"]["id"]

    # Index 3 times so active_index_version reaches 3.
    for _ in range(3):
        idx = await client.post(
            f"/knowledge-bases/{kb_id}/documents/{doc_id}:index",
            headers=headers,
        )
        assert idx.status_code == 202
        job_id = idx.json()["data"]["job"]["id"]
        for _wait in range(100):
            st = (await client.get(f"/jobs/{job_id}", headers=headers)).json()["data"]["status"]
            if st == "succeeded":
                break
            await asyncio.sleep(0.03)

    doc_now = (
        await client.get(f"/knowledge-bases/{kb_id}/documents/{doc_id}", headers=headers)
    ).json()["data"]
    assert doc_now["activeIndexVersion"] == 3

    # Inject stale v1 and v2 vectors alongside live v3 vectors.
    for stale_ver in (1, 2):
        await vector_store.upsert_chunks(
            [
                VectorChunkRecord(
                    chunk_id=f"{doc_id}:v{stale_ver}:c0",
                    owner_user_id=user_id,
                    knowledge_base_id=kb_id,
                    document_id=doc_id,
                    index_version=stale_ver,
                    knowledge_type="document",
                    chunk_index=0,
                    content=f"stale version {stale_ver}",
                    heading_path=None,
                    page_number=None,
                    vector=(1.0, 0.0, 0.0, 0.0),
                )
            ]
        )

    # Delayed legacy cleanup job from v2 (excludeIndexVersion=2) running while v3 is active!
    legacy_job = await container.job_repository.enqueue(
        job_id="job_stale_legacy_exclude",
        owner_user_id=user_id,
        job_type=JOB_TYPE_DOCUMENT_CLEANUP_VECTORS,
        resource_id=doc_id,
        payload={"documentId": doc_id, "excludeIndexVersion": 2},
        max_attempts=1,
        request_id=None,
        now=container.document_service._clock(),  # type: ignore[attr-defined]
    )
    res_legacy = await container.document_service.handle_vector_cleanup_job(
        JobContext(job=legacy_job, runtime=container.job_runtime)
    )
    assert res_legacy["maxIndexVersion"] == 1
    # v1 removed, BOTH v2 and active v3 survived!
    remaining_versions = {rec.index_version for rec in vector_store.records.values()}
    assert 1 not in remaining_versions
    assert 3 in remaining_versions

    # Simulate maxIndexVersion=2 cleanup -> removes v2 while preserving active v3.
    bounded_job = await container.job_repository.enqueue(
        job_id="job_bounded_max",
        owner_user_id=user_id,
        job_type=JOB_TYPE_DOCUMENT_CLEANUP_VECTORS,
        resource_id=doc_id,
        payload={"documentId": doc_id, "maxIndexVersion": 2},
        max_attempts=1,
        request_id=None,
        now=container.document_service._clock(),  # type: ignore[attr-defined]
    )
    await container.document_service.handle_vector_cleanup_job(
        JobContext(job=bounded_job, runtime=container.job_runtime)
    )
    assert {rec.index_version for rec in vector_store.records.values()} == {3}

    # Refuses full purge or active-version onlyIndexVersion while document is still active.
    active_purge = await container.job_repository.enqueue(
        job_id="job_bad_purge",
        owner_user_id=user_id,
        job_type=JOB_TYPE_DOCUMENT_CLEANUP_VECTORS,
        resource_id=doc_id,
        payload={"documentId": doc_id},
        max_attempts=1,
        request_id=None,
        now=container.document_service._clock(),  # type: ignore[attr-defined]
    )
    purge_res = await container.document_service.handle_vector_cleanup_job(
        JobContext(job=active_purge, runtime=container.job_runtime)
    )
    assert purge_res["skipped"] is True
    assert {rec.index_version for rec in vector_store.records.values()} == {3}


def test_p1_alembic_autogenerate_has_zero_schema_or_index_drift(tmp_path: Path) -> None:
    db_file = tmp_path / "autogenerate_check.sqlite3"
    run_alembic_upgrade(db_file)

    engine = sa.create_engine(f"sqlite:///{db_file.as_posix()}")
    try:
        with engine.connect() as conn:

            def include_object(
                _obj: object,
                name: str | None,
                type_: str,
                _reflected: bool,
                _compare_to: object,
            ) -> bool:
                if type_ == "table" and name is not None and name.startswith("document_chunks_fts"):
                    return False
                return True

            ctx = MigrationContext.configure(
                conn,
                opts={"include_object": include_object, "compare_type": False},
            )
            diffs = compare_metadata(ctx, Base.metadata)
            assert diffs == [], f"Unexpected Alembic schema/index drift: {diffs}"
    finally:
        engine.dispose()


async def test_p1_unmatched_404_metrics_bucket_rate_limit_eviction_and_unmigrated_ready(
    client: AsyncClient,
    tmp_path: Path,
    clock: MutableClock,
) -> None:
    _user_id, token = await _register_user(client, "ops-check@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    # Hit two arbitrary 404 paths -> MUST collapse into "GET <unmatched>".
    r1 = await client.get("/nonexistent/secret-user-123")
    r2 = await client.get("/nonexistent/secret-user-456")
    assert r1.status_code == 404
    assert r2.status_code == 404

    metrics_data = (await client.get("/metrics", headers=headers)).json()["data"]
    by_route = metrics_data["byRoute"]
    assert "GET <unmatched>" in by_route
    assert by_route["GET <unmatched>"]["count"] == 2
    assert "/nonexistent/secret-user-123" not in str(by_route)

    # Bounded rate limiter evicts stale buckets and returns Retry-After header.
    now_holder = {"t": 100.0}
    limiter = SlidingWindowRateLimiter(
        window_seconds=10,
        max_requests=1,
        max_keys=3,
        clock=lambda: now_holder["t"],
    )
    limiter.check("ip:1")
    try:
        limiter.check("ip:1")
        raise AssertionError("Expected RATE_LIMITED")
    except AppError as exc:
        assert exc.code == "RATE_LIMITED"
        assert int(exc.headers["Retry-After"]) >= 1

    now_holder["t"] = 120.0
    limiter.check("ip:2")
    assert limiter.tracked_keys == 1  # ip:1 stale bucket evicted

    # Empty unmigrated SQLite file MUST return 503 on /ready.
    empty_db = tmp_path / "empty_unmigrated.sqlite3"
    empty_cfg = make_test_config(f"sqlite+aiosqlite:///{empty_db.as_posix()}")
    empty_container = build_app_container(config=empty_cfg, clock=clock)
    empty_app = create_app(container=empty_container)
    transport = ASGITransport(app=empty_app, raise_app_exceptions=False)
    try:
        async with AsyncClient(transport=transport, base_url="http://testserver") as empty_client:
            ready_resp = await empty_client.get("/ready")
            assert ready_resp.status_code == 503
            body = ready_resp.json()["data"]
            assert body["ready"] is False
            assert body["checks"]["database"]["ok"] is False
    finally:
        await empty_container.shutdown()


def test_p1_error_catalog_matches_typescript_api_contracts() -> None:
    ts_source = (REPO_ROOT / "packages" / "api-contracts" / "src" / "errors.ts").read_text(
        encoding="utf-8"
    )
    match = re.search(r"export const ERROR_CODES = \[(.*?)\] as const;", ts_source, re.DOTALL)
    assert match is not None
    ts_codes = set(re.findall(r'"([A-Z0-9_]+)"', match.group(1)))
    assert ts_codes == set(ERROR_CATALOG.keys())
