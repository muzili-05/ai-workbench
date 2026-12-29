"""Tests for secret redaction, request-ID sanitization, logging hygiene, and system endpoints."""

from __future__ import annotations

from fastapi import FastAPI
from httpx import AsyncClient

from workbench.observability import (
    configure_logging,
    redact_text,
    redact_value,
    sanitize_request_id,
)


def test_request_id_sanitization() -> None:
    assert sanitize_request_id("req_valid-1.2") == "req_valid-1.2"
    generated_invalid = sanitize_request_id("bad\r\nX-Injected: yes")
    assert generated_invalid.startswith("req_")
    assert "\r" not in generated_invalid
    generated_too_long = sanitize_request_id("a" * 100)
    assert generated_too_long.startswith("req_")


def test_deep_key_and_regex_secret_redaction() -> None:
    raw_text = (
        "Failed calling https://admin:s3cr3tPass@db.internal:5432 with "
        "Authorization: Bearer abcdef1234567890 and key sk-live-1234567890abcdef "
        "plus AKID9876543210ABCDEF"
    )
    scrubbed = redact_text(raw_text)
    assert "s3cr3tPass" not in scrubbed
    assert "abcdef1234567890" not in scrubbed
    assert "sk-live-1234567890abcdef" not in scrubbed
    assert "AKID9876543210ABCDEF" not in scrubbed

    nested = redact_value(
        {
            "email": "alice@example.com",
            "apiKey": "plain-secret",
            "nested": {"cookie": "sid=123", "safe": "ok", "msg": "Bearer secret_token_value"},
        }
    )
    assert nested["email"] == "[REDACTED]"
    assert nested["apiKey"] == "[REDACTED]"
    assert nested["nested"]["cookie"] == "[REDACTED]"
    assert nested["nested"]["safe"] == "ok"
    assert "secret_token_value" not in nested["nested"]["msg"]


def test_structured_logger_disables_propagation() -> None:
    logger = configure_logging("INFO")
    assert logger.propagate is False


async def test_health_ready_metrics_and_global_500_envelope(
    app: FastAPI,
    client: AsyncClient,
) -> None:
    @app.get("/_test/boom")
    async def boom() -> None:
        raise RuntimeError("boom with sk-secret-1234567890abcdef")

    health_resp = await client.get("/health", headers={"X-Request-ID": "trace-ok-1"})
    assert health_resp.status_code == 200
    assert health_resp.headers["X-Request-ID"] == "trace-ok-1"
    body = health_resp.json()
    assert body["ok"] is True
    assert body["data"]["status"] == "ok"
    assert body["meta"]["requestId"] == "trace-ok-1"

    ready_resp = await client.get("/ready")
    assert ready_resp.status_code == 200
    ready_body = ready_resp.json()
    assert ready_body["data"]["ready"] is True
    assert "sqlite" in ready_body["data"]["checks"]["database"]["detail"]
    # Ensure raw filesystem path is not disclosed.
    assert ".sqlite3" not in ready_resp.text

    # /metrics requires authentication.
    unauth_metrics = await client.get("/metrics")
    assert unauth_metrics.status_code == 401
    assert unauth_metrics.json()["error"]["code"] == "AUTH_UNAUTHENTICATED"

    # Unhandled 500 returns unified error envelope with X-Request-ID and zero secret leak.
    boom_resp = await client.get("/_test/boom", headers={"X-Request-ID": "req_boom_1"})
    assert boom_resp.status_code == 500
    assert boom_resp.headers["X-Request-ID"] == "req_boom_1"
    boom_body = boom_resp.json()
    assert boom_body["ok"] is False
    assert boom_body["error"]["code"] == "SYSTEM_INTERNAL_ERROR"
    assert "sk-secret" not in boom_resp.text
