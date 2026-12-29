"""Owner-scoped MCP connection service with SSRF validation and zero hardcoded vendor seeding."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any
from uuid import uuid4

from workbench.config import McpSettings
from workbench.errors import AppError
from workbench.mcp.client import (
    GovernedMcpClient,
    McpClientError,
    McpDiscoveryResult,
    McpServerConfig,
    McpToolDefinition,
    McpTransportKind,
)
from workbench.mcp.repository import McpConnectionRecord, McpConnectionRepository
from workbench.mcp.ssrf import HostnameResolver, default_hostname_resolver, validate_mcp_url
from workbench.observability import redact_text
from workbench.storage.models import utc_now

SUPPORTED_TRANSPORTS = frozenset({"sse", "streamable_http"})
MAX_MCP_HEADERS = 16


class McpConnectionService:
    """Manages user MCP connections and governed tool discovery/invocation."""

    def __init__(
        self,
        *,
        repository: McpConnectionRepository,
        client: GovernedMcpClient,
        settings: McpSettings,
        resolver: HostnameResolver = default_hostname_resolver,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._repo = repository
        self._client = client
        self._settings = settings
        self._resolver = resolver
        self._clock = clock

    async def list_connections(self, *, owner_user_id: str) -> list[McpConnectionRecord]:
        return await self._repo.list_for_owner(owner_user_id=owner_user_id)

    async def get_connection(
        self,
        *,
        owner_user_id: str,
        connection_id: str,
    ) -> McpConnectionRecord:
        record = await self._repo.get(owner_user_id=owner_user_id, connection_id=connection_id)
        if record is None:
            raise AppError("RESOURCE_NOT_FOUND", "MCP connection not found.")
        return record

    async def create_connection(
        self,
        *,
        owner_user_id: str,
        name: str,
        transport: str,
        url: str,
        headers: Mapping[str, str] | None = None,
        enabled: bool = True,
        timeout_seconds: int | None = None,
        retries: int | None = None,
    ) -> McpConnectionRecord:
        clean_name = _validate_name(name)
        clean_transport = _validate_transport(transport)
        clean_url = await validate_mcp_url(
            url,
            allow_local_allowlist=self._settings.allow_local_allowlist,
            resolver=self._resolver,
        )
        clean_headers = _validate_headers(headers or {})
        eff_timeout = (
            timeout_seconds
            if timeout_seconds is not None
            else self._settings.default_timeout_seconds
        )
        eff_retries = retries if retries is not None else self._settings.default_retries
        _validate_governance_bounds(eff_timeout, eff_retries)

        return await self._repo.create(
            connection_id=f"mcp_{uuid4().hex}",
            owner_user_id=owner_user_id,
            name=clean_name,
            transport=clean_transport,
            url=clean_url,
            headers=clean_headers,
            enabled=enabled,
            timeout_seconds=eff_timeout,
            retries=eff_retries,
            now=self._clock(),
        )

    async def update_connection(
        self,
        *,
        owner_user_id: str,
        connection_id: str,
        name: str,
        transport: str,
        url: str,
        headers: Mapping[str, str] | None = None,
        enabled: bool = True,
        timeout_seconds: int = 15,
        retries: int = 1,
    ) -> McpConnectionRecord:
        clean_name = _validate_name(name)
        clean_transport = _validate_transport(transport)
        clean_url = await validate_mcp_url(
            url,
            allow_local_allowlist=self._settings.allow_local_allowlist,
            resolver=self._resolver,
        )
        clean_headers = _validate_headers(headers) if headers is not None else None
        _validate_governance_bounds(timeout_seconds, retries)

        updated = await self._repo.update(
            owner_user_id=owner_user_id,
            connection_id=connection_id,
            name=clean_name,
            transport=clean_transport,
            url=clean_url,
            headers=clean_headers,
            enabled=enabled,
            timeout_seconds=timeout_seconds,
            retries=retries,
            now=self._clock(),
        )
        if updated is None:
            raise AppError("RESOURCE_NOT_FOUND", "MCP connection not found.")
        self._client.invalidate_server(connection_id)
        return updated

    async def delete_connection(self, *, owner_user_id: str, connection_id: str) -> bool:
        deleted = await self._repo.delete(
            owner_user_id=owner_user_id,
            connection_id=connection_id,
        )
        if not deleted:
            raise AppError("RESOURCE_NOT_FOUND", "MCP connection not found.")
        self._client.invalidate_server(connection_id)
        return True

    async def check_connection(
        self,
        *,
        owner_user_id: str,
        connection_id: str,
    ) -> tuple[McpConnectionRecord, list[McpToolDefinition]]:
        record = await self.get_connection(
            owner_user_id=owner_user_id,
            connection_id=connection_id,
        )
        server = _to_server_config(record)
        tools: list[McpToolDefinition] = []
        error_msg: str | None = None
        try:
            tools = await self._client.discover_server_tools(server, bypass_cache=True)
        except (McpClientError, AppError) as exc:
            error_msg = redact_text(str(exc))[:500]

        tool_payloads: list[dict[str, Any]] = [
            {
                "name": tool.name,
                "description": tool.description,
                "inputSchema": tool.input_schema,
            }
            for tool in tools
        ]
        updated = await self._repo.save_check_result(
            owner_user_id=owner_user_id,
            connection_id=connection_id,
            ok=error_msg is None,
            error=error_msg,
            discovered_tools=tool_payloads,
            checked_at=self._clock(),
        )
        if updated is None:
            raise AppError("RESOURCE_NOT_FOUND", "MCP connection not found.")
        return updated, tools

    async def discover_enabled_tools(
        self,
        *,
        owner_user_id: str,
        reserved_names: Sequence[str] = (),
    ) -> McpDiscoveryResult:
        records = await self._repo.list_for_owner(
            owner_user_id=owner_user_id,
            enabled_only=True,
        )
        if not records:
            return McpDiscoveryResult(tools=(), warnings=())
        servers = [_to_server_config(rec) for rec in records]
        return await self._client.discover_tools(servers, reserved_names=reserved_names)


def _to_server_config(record: McpConnectionRecord) -> McpServerConfig:
    return McpServerConfig(
        server_id=record.id,
        name=record.name,
        transport=record.transport,
        url=record.url,
        headers=dict(record.headers),
        timeout_seconds=record.timeout_seconds,
        retries=record.retries,
    )


def _validate_name(name: str) -> str:
    cleaned = name.strip()
    if not cleaned or len(cleaned) > 120:
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            "MCP connection name must be between 1 and 120 characters.",
        )
    return cleaned


def _validate_transport(transport: str) -> McpTransportKind:
    cleaned = transport.strip().lower()
    if cleaned not in SUPPORTED_TRANSPORTS:
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            "MCP transport must be 'sse' or 'streamable_http'.",
        )
    return "streamable_http" if cleaned == "streamable_http" else "sse"


def _validate_headers(headers: Mapping[str, str]) -> dict[str, str]:
    if len(headers) > MAX_MCP_HEADERS:
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            f"MCP connection supports at most {MAX_MCP_HEADERS} headers.",
        )
    cleaned: dict[str, str] = {}
    for key, value in headers.items():
        k = key.strip()
        v = value.strip()
        if not k or len(k) > 128 or "\r" in k or "\n" in k:
            raise AppError("VALIDATION_INVALID_ARGUMENT", "Invalid MCP header name.")
        if len(v) > 2048 or "\r" in v or "\n" in v:
            raise AppError("VALIDATION_INVALID_ARGUMENT", "Invalid MCP header value.")
        cleaned[k] = v
    return cleaned


def _validate_governance_bounds(timeout_seconds: int, retries: int) -> None:
    if not 1 <= timeout_seconds <= 300:
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            "MCP timeoutSeconds must be between 1 and 300.",
        )
    if not 0 <= retries <= 5:
        raise AppError(
            "VALIDATION_INVALID_ARGUMENT",
            "MCP retries must be between 0 and 5.",
        )
