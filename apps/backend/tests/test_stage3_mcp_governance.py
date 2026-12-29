"""Stage 3 MCP governance tests: SSRF guard, caching, retries, fault tolerance, namespacing."""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from tests.conftest import StubMcpTransport, stub_public_dns_resolver
from workbench.api.container import AppContainer
from workbench.errors import AppError
from workbench.mcp.client import McpToolDefinition
from workbench.mcp.ssrf import validate_mcp_url


async def _register(client: AsyncClient, email: str) -> dict[str, str]:
    resp = await client.post(
        "/auth/register",
        json={"email": email, "password": "StrongPassword123!", "displayName": "MCP User"},
    )
    assert resp.status_code == 201
    return {"Authorization": f"Bearer {resp.json()['data']['accessToken']}"}


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://169.254.169.254/latest/meta-data",
        "http://127.0.0.1:19530/sse",
        "http://10.0.0.1:8000/sse",
        "http://192.168.1.5:3000/sse",
        "http://[::1]:9000/sse",
        "http://[::ffff:127.0.0.1]:3000/sse",
        "http://localhost:3000/sse",
        "https://user:pass@public.example/sse",
        "ftp://public.example/sse",
        "http://private.test/sse",
        "http://metadata.test/sse",
    ],
)
async def test_mcp_ssrf_guard_blocks_private_loopback_metadata_and_creds(bad_url: str) -> None:
    with pytest.raises(AppError) as exc_info:
        await validate_mcp_url(bad_url, resolver=stub_public_dns_resolver)
    assert exc_info.value.code == "VALIDATION_INVALID_ARGUMENT"


async def test_mcp_ssrf_allowlist_permits_only_explicit_local_endpoint() -> None:
    allowed = await validate_mcp_url(
        "http://127.0.0.1:3000/sse",
        allow_local_allowlist=("127.0.0.1:3000",),
        resolver=stub_public_dns_resolver,
    )
    assert allowed == "http://127.0.0.1:3000/sse"

    with pytest.raises(AppError):
        await validate_mcp_url(
            "http://127.0.0.1:19530/sse",
            allow_local_allowlist=("127.0.0.1:3000",),
            resolver=stub_public_dns_resolver,
        )


async def test_mcp_crud_no_cls_seeding_header_redaction_and_owner_isolation(
    client: AsyncClient,
    mcp_transport: StubMcpTransport,
) -> None:
    alice = await _register(client, "mcp-alice@example.com")
    bob = await _register(client, "mcp-bob@example.com")

    # Zero hardcoded Tencent CLS auto-seeding for new users.
    initial = await client.get("/mcp/connections", headers=alice)
    assert initial.status_code == 200
    assert initial.json()["data"]["items"] == []

    # SSRF rejected at HTTP boundary.
    ssrf_resp = await client.post(
        "/mcp/connections",
        headers=alice,
        json={"name": "Bad Local", "transport": "sse", "url": "http://169.254.169.254/sse"},
    )
    assert ssrf_resp.status_code == 400

    # Valid public MCP server with secret Authorization header -> header values redacted!
    mcp_transport.tools_by_url["https://mcp.example.com/sse"] = [
        McpToolDefinition(
            name="github_list_repos",
            description="List repositories",
            input_schema={"type": "object", "properties": {}},
            server_id="s1",
            server_name="GitHub MCP",
        )
    ]
    created = await client.post(
        "/mcp/connections",
        headers=alice,
        json={
            "name": "GitHub MCP",
            "transport": "sse",
            "url": "https://mcp.example.com/sse",
            "headers": {"Authorization": "Bearer super_secret_github_token_999"},
            "timeoutSeconds": 10,
            "retries": 1,
        },
    )
    assert created.status_code == 201
    conn = created.json()["data"]
    assert conn["headerKeys"] == ["Authorization"]
    assert "super_secret_github_token_999" not in created.text

    # Duplicate connection name -> 409 BUSINESS_CONFLICT (never unhandled 500).
    dup = await client.post(
        "/mcp/connections",
        headers=alice,
        json={
            "name": "GitHub MCP",
            "transport": "sse",
            "url": "https://mcp2.example.com/sse",
        },
    )
    assert dup.status_code == 409
    assert dup.json()["error"]["code"] == "BUSINESS_CONFLICT"

    # Cross-user isolation: Bob gets 404.
    assert (await client.get(f"/mcp/connections/{conn['id']}", headers=bob)).status_code == 404

    # Connection check discovers tools with retry recovery on transient error.
    mcp_transport.fail_once_urls.add("https://mcp.example.com/sse")
    check = await client.post(f"/mcp/connections/{conn['id']}:check", headers=alice)
    assert check.status_code == 200
    assert check.json()["data"]["ok"] is True
    assert [t["name"] for t in check.json()["data"]["tools"]] == ["github_list_repos"]


async def test_mcp_ttl_cache_fault_tolerance_and_collision_namespacing(
    container: AppContainer,
    client: AsyncClient,
    mcp_transport: StubMcpTransport,
) -> None:
    alice = await _register(client, "mcp-gov@example.com")
    me = (await client.get("/auth/me", headers=alice)).json()["data"]["user"]["id"]

    url_a = "https://alpha.example.com/sse"
    url_b = "https://beta.example.com/sse"
    url_down = "https://down.example.com/sse"

    mcp_transport.tools_by_url[url_a] = [
        McpToolDefinition(
            name="search_items",
            description="Alpha search",
            input_schema={"type": "object", "properties": {}},
            server_id="a",
            server_name="Alpha Server",
        ),
        McpToolDefinition(
            name="knowledge_retrieval",
            description="Collides with builtin tool",
            input_schema={"type": "object", "properties": {}},
            server_id="a",
            server_name="Alpha Server",
        ),
    ]
    mcp_transport.tools_by_url[url_b] = [
        McpToolDefinition(
            name="search_items",
            description="Beta search",
            input_schema={"type": "object", "properties": {}},
            server_id="b",
            server_name="Beta Server",
        )
    ]
    mcp_transport.fail_urls.add(url_down)

    for name, url in [("Alpha Server", url_a), ("Beta Server", url_b), ("Down Server", url_down)]:
        resp = await client.post(
            "/mcp/connections",
            headers=alice,
            json={"name": name, "transport": "sse", "url": url, "retries": 0},
        )
        assert resp.status_code == 201

    # Discovery succeeds despite outage, namespaces collisions, and caches healthy servers.
    first = await container.mcp_service.discover_enabled_tools(
        owner_user_id=me,
        reserved_names=("knowledge_retrieval", "get_current_time", "load_skill"),
    )
    assert len(first.warnings) == 1
    assert "Down Server" in first.warnings[0]
    exposed_names = {tool.exposed_name for tool in first.tools}
    assert "mcp__alpha_server__search_items" in exposed_names
    assert "mcp__beta_server__search_items" in exposed_names
    assert "mcp__alpha_server__knowledge_retrieval" in exposed_names
    assert "knowledge_retrieval" not in exposed_names

    # Second discovery hits TTL cache for healthy servers (zero extra list_tools RPC!).
    calls_before = (mcp_transport.list_calls[url_a], mcp_transport.list_calls[url_b])
    await container.mcp_service.discover_enabled_tools(
        owner_user_id=me,
        reserved_names=("knowledge_retrieval", "get_current_time", "load_skill"),
    )
    assert (mcp_transport.list_calls[url_a], mcp_transport.list_calls[url_b]) == calls_before
