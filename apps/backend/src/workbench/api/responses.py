"""Unified API JSON response envelopes and pagination helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from workbench.errors import ErrorCode, get_error_definition
from workbench.observability import get_request_id, sanitize_request_id


def resolve_request_id(request: Request) -> str:
    existing = getattr(request.state, "request_id", None)
    if isinstance(existing, str) and existing:
        return existing
    ctx_id = get_request_id()
    if ctx_id is not None:
        return ctx_id
    return sanitize_request_id(request.headers.get("x-request-id"))


def response_meta(request: Request) -> dict[str, str]:
    return {
        "requestId": resolve_request_id(request),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def success_response(
    request: Request,
    data: Any,
    *,
    status_code: int = 200,
) -> JSONResponse:
    request_id = resolve_request_id(request)
    return JSONResponse(
        status_code=status_code,
        content={
            "ok": True,
            "data": data,
            "meta": {
                "requestId": request_id,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        },
        headers={"X-Request-ID": request_id},
    )


def error_response(
    request: Request,
    code: ErrorCode | str,
    *,
    message: str | None = None,
    details: Sequence[str] = (),
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    definition = get_error_definition(code)
    request_id = resolve_request_id(request)
    error_body: dict[str, Any] = {
        "code": definition.code,
        "message": message if message is not None else definition.default_message,
        "retryable": definition.retryable,
    }
    if details:
        error_body["details"] = list(details)
    response_headers = {"X-Request-ID": request_id}
    if headers:
        response_headers.update(headers)
    return JSONResponse(
        status_code=definition.http_status,
        content={
            "ok": False,
            "error": error_body,
            "meta": {
                "requestId": request_id,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        },
        headers=response_headers,
    )


def paginated_payload(
    *,
    items: Sequence[Any],
    total: int,
    limit: int,
    offset: int,
) -> dict[str, Any]:
    return {
        "items": list(items),
        "total": total,
        "limit": limit,
        "offset": offset,
        "hasMore": offset + len(items) < total,
    }
