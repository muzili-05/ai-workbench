"""System health, redacted readiness, and authenticated metrics endpoints."""

from __future__ import annotations

from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Request

from workbench import __version__
from workbench.api.container import AppContainer
from workbench.api.dependencies import get_container, get_current_user
from workbench.api.responses import success_response
from workbench.auth.repository import UserRecord

router = APIRouter(tags=["system"])


@router.get("/health")
async def health(
    request: Request,
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    enabled_domains = [profile.domain_id for profile in container.domain_registry.list_enabled()]
    return success_response(
        request,
        {
            "service": container.config.app.project_name,
            "status": "ok",
            "version": __version__,
            "enabledDomains": enabled_domains,
        },
    )


@router.get("/ready")
async def readiness(
    request: Request,
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    db_ok = False
    db_detail = "database check failed"
    try:
        async with container.session_factory() as session:
            await session.execute(sa.text("SELECT 1"))
            dialect = session.bind.dialect.name if session.bind is not None else "unknown"
            # Verify core migrated schema exists so an empty DB file never reports ready=true.
            await session.execute(sa.text("SELECT 1 FROM users LIMIT 1"))
            await session.execute(sa.text("SELECT 1 FROM background_jobs LIMIT 1"))
            db_ok = True
            db_detail = f"connected ({dialect})"
    except Exception:
        db_ok = False
        db_detail = "unavailable or schema not migrated"

    runtime_ok = container.job_runtime.is_running
    checks = {
        "database": {"ok": db_ok, "detail": db_detail},
        "jobRuntime": {
            "ok": runtime_ok,
            "detail": "running" if runtime_ok else "stopped",
        },
    }
    ready = db_ok and runtime_ok
    return success_response(
        request,
        {"ready": ready, "checks": checks},
        status_code=200 if ready else 503,
    )


@router.get("/metrics")
async def metrics(
    request: Request,
    container: Annotated[AppContainer, Depends(get_container)],
    _user: Annotated[UserRecord, Depends(get_current_user)],
) -> object:
    snapshot = container.metrics.snapshot()
    return success_response(
        request,
        {
            "requestCount": snapshot.request_count,
            "failureCount": snapshot.failure_count,
            "averageLatencyMs": snapshot.average_latency_ms,
            "byRoute": {
                route: {
                    "count": item.count,
                    "errorCount": item.error_count,
                    "avgLatencyMs": item.avg_latency_ms,
                }
                for route, item in snapshot.by_route.items()
            },
        },
    )
