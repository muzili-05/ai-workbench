"""Thin FastAPI application factory wiring lifespan, CORS, observability, errors, and routers."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from time import monotonic
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.base import RequestResponseEndpoint

from workbench import __version__
from workbench.api.container import AppContainer, build_app_container
from workbench.api.responses import error_response
from workbench.api.routers import aiops as aiops_router
from workbench.api.routers import auth as auth_router
from workbench.api.routers import chat as chat_router
from workbench.api.routers import feedback as feedback_router
from workbench.api.routers import jobs as jobs_router
from workbench.api.routers import knowledge as knowledge_router
from workbench.api.routers import mcp as mcp_router
from workbench.api.routers import system as system_router
from workbench.api.routers import workflows as workflows_router
from workbench.config import WorkbenchConfig
from workbench.errors import AppError
from workbench.observability import (
    configure_logging,
    elapsed_ms,
    emit_event,
    redact_text,
    reset_request_id,
    sanitize_request_id,
    set_request_id,
)
from workbench.storage.models import utc_now


def create_app(
    *,
    container: AppContainer | None = None,
    config: WorkbenchConfig | None = None,
    config_path: Path | str | None = None,
    database_url: str | None = None,
    clock: Callable[[], datetime] = utc_now,
) -> FastAPI:
    """Create and configure the AI Workbench FastAPI application."""
    resolved_container = (
        container
        if container is not None
        else build_app_container(
            config=config,
            config_path=config_path,
            database_url=database_url,
            clock=clock,
        )
    )
    logger = configure_logging(resolved_container.config.backend.log_level)

    @asynccontextmanager
    async def lifespan(_application: FastAPI) -> AsyncGenerator[None, None]:
        await resolved_container.startup()
        try:
            yield
        finally:
            await resolved_container.shutdown()

    app = FastAPI(
        title=resolved_container.config.frontend.title,
        version=__version__,
        lifespan=lifespan,
    )
    app.state.container = resolved_container

    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(resolved_container.config.backend.cors_allowed_origins),
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Request-ID", "Last-Event-ID"],
    )

    @app.middleware("http")
    async def observe_request(request: Request, call_next: RequestResponseEndpoint) -> Response:
        request_id = sanitize_request_id(request.headers.get("x-request-id"))
        request.state.request_id = request_id
        token = set_request_id(request_id)
        started_at = monotonic()
        response: Response | None = None
        try:
            response = await call_next(request)
            response.headers["X-Request-ID"] = request_id
            return response
        except Exception as exc:
            emit_event(
                logger,
                "request.unhandled_exception",
                method=request.method,
                path=redact_text(request.url.path),
                errorType=exc.__class__.__name__,
                error=redact_text(str(exc)),
            )
            response = error_response(request, "SYSTEM_INTERNAL_ERROR")
            return response
        finally:
            status_code = response.status_code if response is not None else 500
            latency = elapsed_ms(started_at)
            route_obj: Any = request.scope.get("route")
            route_path = getattr(route_obj, "path", None)
            route_template = str(route_path) if isinstance(route_path, str) else "<unmatched>"
            resolved_container.metrics.record(
                method=request.method,
                route=route_template,
                status_code=status_code,
                latency_ms=latency,
            )
            emit_event(
                logger,
                "request.complete",
                method=request.method,
                path=redact_text(request.url.path),
                route=route_template,
                status=status_code,
                latencyMs=latency,
            )
            reset_request_id(token)

    async def handle_app_error(request: Request, exc: Exception) -> Response:
        assert isinstance(exc, AppError)
        emit_event(logger, "request.error", errorCode=exc.code)
        return error_response(
            request,
            exc.code,
            message=exc.message,
            details=exc.details,
            headers=exc.headers,
        )

    async def handle_validation_error(request: Request, exc: Exception) -> Response:
        assert isinstance(exc, RequestValidationError)
        errors = exc.errors()
        has_missing = any(item.get("type") == "missing" for item in errors)
        code = "VALIDATION_MISSING_FIELD" if has_missing else "VALIDATION_INVALID_ARGUMENT"
        details = [
            f"{'.'.join(str(part) for part in item.get('loc', ()))}: {item.get('msg', 'invalid')}"
            for item in errors[:10]
        ]
        emit_event(logger, "request.validation_error", errorCode=code)
        return error_response(request, code, details=details)

    async def handle_unexpected_error(request: Request, exc: Exception) -> Response:
        emit_event(
            logger,
            "request.internal_error",
            errorType=exc.__class__.__name__,
            error=redact_text(str(exc)),
        )
        return error_response(request, "SYSTEM_INTERNAL_ERROR")

    app.add_exception_handler(AppError, handle_app_error)
    app.add_exception_handler(RequestValidationError, handle_validation_error)
    app.add_exception_handler(Exception, handle_unexpected_error)

    app.include_router(system_router.router)
    app.include_router(auth_router.router)
    app.include_router(jobs_router.router)
    app.include_router(knowledge_router.router)
    app.include_router(chat_router.router)
    app.include_router(mcp_router.router)
    app.include_router(feedback_router.router)
    app.include_router(workflows_router.router)
    app.include_router(aiops_router.router)
    return app
