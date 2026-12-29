"""Unified error code catalog and application exception hierarchy."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

ErrorCode = Literal[
    "AUTH_UNAUTHENTICATED",
    "AUTH_INVALID_CREDENTIALS",
    "AUTH_SESSION_EXPIRED",
    "AUTH_SESSION_REVOKED",
    "AUTH_FORBIDDEN",
    "VALIDATION_INVALID_ARGUMENT",
    "VALIDATION_MISSING_FIELD",
    "RESOURCE_NOT_FOUND",
    "BUSINESS_CONFLICT",
    "RATE_LIMITED",
    "SYSTEM_UNAVAILABLE",
    "SYSTEM_INTERNAL_ERROR",
]


@dataclass(frozen=True, slots=True)
class ErrorDefinition:
    code: ErrorCode
    http_status: int
    retryable: bool
    default_message: str


ERROR_CATALOG: dict[ErrorCode, ErrorDefinition] = {
    "AUTH_UNAUTHENTICATED": ErrorDefinition(
        code="AUTH_UNAUTHENTICATED",
        http_status=401,
        retryable=False,
        default_message="Authentication is required.",
    ),
    "AUTH_INVALID_CREDENTIALS": ErrorDefinition(
        code="AUTH_INVALID_CREDENTIALS",
        http_status=401,
        retryable=False,
        default_message="Email or password is incorrect.",
    ),
    "AUTH_SESSION_EXPIRED": ErrorDefinition(
        code="AUTH_SESSION_EXPIRED",
        http_status=401,
        retryable=False,
        default_message="Session has expired. Please sign in again.",
    ),
    "AUTH_SESSION_REVOKED": ErrorDefinition(
        code="AUTH_SESSION_REVOKED",
        http_status=401,
        retryable=False,
        default_message="Session has been revoked.",
    ),
    "AUTH_FORBIDDEN": ErrorDefinition(
        code="AUTH_FORBIDDEN",
        http_status=403,
        retryable=False,
        default_message="Access to this resource is forbidden.",
    ),
    "VALIDATION_INVALID_ARGUMENT": ErrorDefinition(
        code="VALIDATION_INVALID_ARGUMENT",
        http_status=400,
        retryable=False,
        default_message="Request argument is invalid.",
    ),
    "VALIDATION_MISSING_FIELD": ErrorDefinition(
        code="VALIDATION_MISSING_FIELD",
        http_status=422,
        retryable=False,
        default_message="Required request field is missing.",
    ),
    "RESOURCE_NOT_FOUND": ErrorDefinition(
        code="RESOURCE_NOT_FOUND",
        http_status=404,
        retryable=False,
        default_message="Requested resource was not found.",
    ),
    "BUSINESS_CONFLICT": ErrorDefinition(
        code="BUSINESS_CONFLICT",
        http_status=409,
        retryable=False,
        default_message="Request conflicts with current resource state.",
    ),
    "RATE_LIMITED": ErrorDefinition(
        code="RATE_LIMITED",
        http_status=429,
        retryable=True,
        default_message="Too many requests. Please try again later.",
    ),
    "SYSTEM_UNAVAILABLE": ErrorDefinition(
        code="SYSTEM_UNAVAILABLE",
        http_status=503,
        retryable=True,
        default_message="Dependent service is temporarily unavailable.",
    ),
    "SYSTEM_INTERNAL_ERROR": ErrorDefinition(
        code="SYSTEM_INTERNAL_ERROR",
        http_status=500,
        retryable=True,
        default_message="An internal server error occurred.",
    ),
}


def get_error_definition(code: str) -> ErrorDefinition:
    """Resolve an error definition safely without raising KeyError."""
    if code in ERROR_CATALOG:
        return ERROR_CATALOG[code]  # type: ignore[index]
    return ERROR_CATALOG["SYSTEM_INTERNAL_ERROR"]


class AppError(Exception):
    """Domain/API exception that maps deterministically to the unified error envelope."""

    def __init__(
        self,
        code: ErrorCode,
        message: str | None = None,
        *,
        details: tuple[str, ...] = (),
        headers: Mapping[str, str] | None = None,
    ) -> None:
        definition = get_error_definition(code)
        self.code: ErrorCode = definition.code
        self.http_status: int = definition.http_status
        self.retryable: bool = definition.retryable
        self.message: str = message if message is not None else definition.default_message
        self.details: tuple[str, ...] = details
        self.headers: dict[str, str] = dict(headers) if headers is not None else {}
        super().__init__(self.message)
