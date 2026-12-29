"""Tests for async Auth lifecycle, session TTL, idle expiry, touch throttling, and rate limiting."""

from __future__ import annotations

from pathlib import Path

from httpx import ASGITransport, AsyncClient

from tests.conftest import MutableClock, make_test_config
from workbench.api.app import create_app
from workbench.api.container import build_app_container


async def test_auth_full_lifecycle_and_validation(client: AsyncClient) -> None:
    # Missing field -> 422 VALIDATION_MISSING_FIELD.
    missing = await client.post("/auth/register", json={"email": "a@example.com"})
    assert missing.status_code == 422
    assert missing.json()["error"]["code"] == "VALIDATION_MISSING_FIELD"

    # Invalid email -> 400.
    bad_email = await client.post(
        "/auth/register",
        json={"email": "@.", "password": "strongpassword123", "displayName": "Alice"},
    )
    assert bad_email.status_code == 400

    # Oversized password (>128 chars, Argon2 DoS guard) -> 400.
    huge_pw = await client.post(
        "/auth/register",
        json={"email": "alice@example.com", "password": "x" * 200, "displayName": "Alice"},
    )
    assert huge_pw.status_code == 400

    # Valid registration.
    reg = await client.post(
        "/auth/register",
        json={
            "email": "Alice@Example.com",
            "password": "strongpassword123",
            "displayName": "Alice",
        },
    )
    assert reg.status_code == 201
    reg_data = reg.json()["data"]
    token_1 = reg_data["accessToken"]
    assert reg_data["user"]["email"] == "alice@example.com"
    assert reg_data["expiresAt"]

    # Duplicate email -> 409.
    dup = await client.post(
        "/auth/register",
        json={
            "email": "alice@example.com",
            "password": "strongpassword123",
            "displayName": "Alice 2",
        },
    )
    assert dup.status_code == 409
    assert dup.json()["error"]["code"] == "BUSINESS_CONFLICT"

    # Login creates second session; /auth/sessions shows both.
    login_resp = await client.post(
        "/auth/login",
        json={"email": "alice@example.com", "password": "strongpassword123"},
    )
    assert login_resp.status_code == 200
    token_2 = login_resp.json()["data"]["accessToken"]

    sessions_resp = await client.get(
        "/auth/sessions",
        headers={"Authorization": f"Bearer {token_2}"},
    )
    assert sessions_resp.status_code == 200
    assert len(sessions_resp.json()["data"]["items"]) == 2

    # Authenticated /metrics works and records routes.
    metrics_resp = await client.get("/metrics", headers={"Authorization": f"Bearer {token_2}"})
    assert metrics_resp.status_code == 200
    assert metrics_resp.json()["data"]["requestCount"] >= 1

    # Logout single session revokes token_1 but keeps token_2 valid.
    logout_1 = await client.post("/auth/logout", headers={"Authorization": f"Bearer {token_1}"})
    assert logout_1.status_code == 200
    assert logout_1.json()["data"]["revoked"] is True

    revoked_me = await client.get("/auth/me", headers={"Authorization": f"Bearer {token_1}"})
    assert revoked_me.status_code == 401
    assert revoked_me.json()["error"]["code"] == "AUTH_SESSION_REVOKED"

    still_valid = await client.get("/auth/me", headers={"Authorization": f"Bearer {token_2}"})
    assert still_valid.status_code == 200

    # Logout-all revokes remaining sessions.
    logout_all = await client.post(
        "/auth/logout-all", headers={"Authorization": f"Bearer {token_2}"}
    )
    assert logout_all.status_code == 200
    assert logout_all.json()["data"]["revokedCount"] == 1


async def test_session_touch_throttling_and_ttl_expiration(
    client: AsyncClient,
    clock: MutableClock,
) -> None:
    reg = await client.post(
        "/auth/register",
        json={
            "email": "ttl@example.com",
            "password": "strongpassword123",
            "displayName": "TTL User",
        },
    )
    token = reg.json()["data"]["accessToken"]
    headers = {"Authorization": f"Bearer {token}"}

    me_0 = (await client.get("/auth/me", headers=headers)).json()["data"]["session"]
    first_seen = me_0["lastSeenAt"]

    # Advance 30s (< 60s throttle): lastSeenAt must NOT rewrite DB.
    clock.advance(seconds=30)
    me_1 = (await client.get("/auth/me", headers=headers)).json()["data"]["session"]
    assert me_1["lastSeenAt"] == first_seen

    # Advance another 40s (total 70s >= 60s throttle): lastSeenAt updates.
    clock.advance(seconds=40)
    me_2 = (await client.get("/auth/me", headers=headers)).json()["data"]["session"]
    assert me_2["lastSeenAt"] != first_seen

    # Advance past idle timeout (600s) -> AUTH_SESSION_EXPIRED.
    clock.advance(seconds=601)
    expired_idle = await client.get("/auth/me", headers=headers)
    assert expired_idle.status_code == 401
    assert expired_idle.json()["error"]["code"] == "AUTH_SESSION_EXPIRED"


async def test_login_rate_limiting(migrated_db_path: Path, clock: MutableClock) -> None:
    db_url = f"sqlite+aiosqlite:///{migrated_db_path.as_posix()}"
    cfg = make_test_config(db_url, rate_limit_max_requests=2)
    built = build_app_container(config=cfg, clock=clock)
    await built.startup()
    app = create_app(container=built)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    try:
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            for _ in range(2):
                resp = await client.post(
                    "/auth/login",
                    json={"email": "nobody@example.com", "password": "wrongpassword"},
                )
                assert resp.status_code == 401
            third = await client.post(
                "/auth/login",
                json={"email": "nobody@example.com", "password": "wrongpassword"},
            )
            assert third.status_code == 429
            assert third.json()["error"]["code"] == "RATE_LIMITED"
    finally:
        await built.shutdown()
