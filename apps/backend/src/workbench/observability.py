"""Structured JSON logging, deep secret/PII redaction, request correlation, and metrics."""

from __future__ import annotations

import json
import logging
import re
import sys
from collections.abc import Mapping
from contextvars import ContextVar, Token
from dataclasses import dataclass
from datetime import datetime, timezone
from time import monotonic
from typing import Any, cast
from uuid import uuid4

_REQUEST_ID_VAR: ContextVar[str | None] = ContextVar("workbench_request_id", default=None)
_VALID_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

_SENSITIVE_KEY_EXACT = frozenset(
    {
        "authorization",
        "cookie",
        "set-cookie",
        "password",
        "passwd",
        "secret",
        "token",
        "access_token",
        "refresh_token",
        "api_key",
        "apikey",
        "secret_key",
        "secret_id",
        "private_key",
        "credential",
        "credentials",
        "email",
    }
)
_SENSITIVE_KEY_SUFFIXES = (
    "password",
    "secret",
    "token",
    "apikey",
    "api_key",
    "secretkey",
    "secret_key",
    "credential",
    "authorization",
)

_SECRET_TEXT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer [REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bAKID[A-Za-z0-9]{12,}\b"), "[REDACTED_CLOUD_ID]"),
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
        "[REDACTED_JWT]",
    ),
    (re.compile(r"(https?://)([^:@/\s]+):([^@/\s]+)@"), r"\1[REDACTED]:[REDACTED]@"),
)

LOGGER_NAME = "workbench"


def sanitize_request_id(raw: str | None) -> str:
    """Validate incoming X-Request-ID or mint a fresh safe correlation ID."""
    if raw is not None:
        candidate = raw.strip()
        if _VALID_REQUEST_ID_RE.fullmatch(candidate):
            return candidate
    return f"req_{uuid4().hex}"


def get_request_id() -> str | None:
    return _REQUEST_ID_VAR.get()


def set_request_id(request_id: str | None) -> Token[str | None]:
    return _REQUEST_ID_VAR.set(request_id)


def reset_request_id(token: Token[str | None]) -> None:
    _REQUEST_ID_VAR.reset(token)


def redact_text(value: str) -> str:
    """Scrub bearer tokens, API keys, JWTs, and URL credentials from arbitrary strings."""
    cleaned = value
    for pattern, replacement in _SECRET_TEXT_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


def redact_value(value: Any, *, key_name: str | None = None) -> Any:
    """Recursively redact sensitive keys and secret-bearing string values."""
    if key_name is not None and _is_sensitive_key(key_name):
        return "[REDACTED]"
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        mapping = cast(Mapping[Any, Any], value)
        return {str(k): redact_value(v, key_name=str(k)) for k, v in mapping.items()}
    if isinstance(value, list):
        return [redact_value(item) for item in cast(list[Any], value)]
    if isinstance(value, tuple):
        return [redact_value(item) for item in cast(tuple[Any, ...], value)]
    return value


def _is_sensitive_key(key: str) -> bool:
    normalized = key.strip().lower().replace("-", "_")
    if normalized in _SENSITIVE_KEY_EXACT:
        return True
    return any(normalized.endswith(suffix) for suffix in _SENSITIVE_KEY_SUFFIXES)


def configure_logging(level: str = "INFO") -> logging.Logger:
    """Configure a non-propagating JSON logger for the workbench package."""
    logger = logging.getLogger(LOGGER_NAME)
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    logger.setLevel(numeric_level)
    logger.propagate = False
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
    return logger


def emit_event(logger: logging.Logger, event: str, **fields: Any) -> None:
    """Emit a structured, redacted JSON log record."""
    payload: dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "event": event,
    }
    request_id = get_request_id()
    if request_id is not None:
        payload["requestId"] = request_id
    for key, value in fields.items():
        payload[key] = redact_value(value, key_name=key)
    logger.info(json.dumps(payload, ensure_ascii=False, default=str))


def elapsed_ms(started_at: float) -> float:
    return round((monotonic() - started_at) * 1000.0, 3)


@dataclass(slots=True)
class _RouteBucket:
    count: int = 0
    error_count: int = 0
    total_latency_ms: float = 0.0


@dataclass(frozen=True, slots=True)
class RouteMetricsSnapshot:
    count: int
    error_count: int
    avg_latency_ms: float


@dataclass(frozen=True, slots=True)
class MetricsSnapshot:
    request_count: int
    failure_count: int
    average_latency_ms: float
    by_route: dict[str, RouteMetricsSnapshot]


class RequestMetrics:
    """In-memory per-route request counters and latency averages."""

    def __init__(self) -> None:
        self._total = _RouteBucket()
        self._by_route: dict[str, _RouteBucket] = {}

    def record(self, *, method: str, route: str, status_code: int, latency_ms: float) -> None:
        is_error = status_code >= 500
        self._total.count += 1
        self._total.total_latency_ms += latency_ms
        if is_error:
            self._total.error_count += 1

        route_key = f"{method.upper()} {route}"
        bucket = self._by_route.get(route_key)
        if bucket is None:
            bucket = _RouteBucket()
            self._by_route[route_key] = bucket
        bucket.count += 1
        bucket.total_latency_ms += latency_ms
        if is_error:
            bucket.error_count += 1

    def snapshot(self) -> MetricsSnapshot:
        avg_total = (
            round(self._total.total_latency_ms / self._total.count, 3)
            if self._total.count > 0
            else 0.0
        )
        route_snapshots = {
            key: RouteMetricsSnapshot(
                count=bucket.count,
                error_count=bucket.error_count,
                avg_latency_ms=round(bucket.total_latency_ms / bucket.count, 3)
                if bucket.count > 0
                else 0.0,
            )
            for key, bucket in self._by_route.items()
        }
        return MetricsSnapshot(
            request_count=self._total.count,
            failure_count=self._total.error_count,
            average_latency_ms=avg_total,
            by_route=route_snapshots,
        )
