"""Governed MCP client with TTL discovery cache, fault tolerance, retries, and tool namespacing."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from time import monotonic
from typing import Any, Literal, Protocol, cast

import httpx

from workbench.mcp.ssrf import HostnameResolver, default_hostname_resolver, validate_mcp_url
from workbench.observability import redact_text

McpTransportKind = Literal["sse", "streamable_http"]
_SLUG_RE = re.compile(r"[^a-z0-9]+")


class McpClientError(RuntimeError):
    """Raised when an MCP transport discovery or tool invocation fails."""


def _empty_headers() -> dict[str, str]:
    return {}


@dataclass(frozen=True, slots=True)
class McpServerConfig:
    server_id: str
    name: str
    transport: McpTransportKind
    url: str
    headers: Mapping[str, str] = field(default_factory=_empty_headers)
    timeout_seconds: int = 15
    retries: int = 1


@dataclass(frozen=True, slots=True)
class McpToolDefinition:
    name: str
    description: str
    input_schema: dict[str, Any]
    server_id: str
    server_name: str


@dataclass(frozen=True, slots=True)
class ResolvedMcpTool:
    exposed_name: str
    original_name: str
    description: str
    input_schema: dict[str, Any]
    server: McpServerConfig
    namespaced: bool


@dataclass(frozen=True, slots=True)
class McpDiscoveryResult:
    tools: tuple[ResolvedMcpTool, ...]
    warnings: tuple[str, ...]


class McpTransport(Protocol):
    async def list_tools(self, server: McpServerConfig) -> list[McpToolDefinition]: ...

    async def call_tool(
        self,
        server: McpServerConfig,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> str: ...


class OfficialMcpSdkTransport:
    """Real MCP transport over SSE or Streamable HTTP with full initialize+RPC timeouts."""

    async def list_tools(self, server: McpServerConfig) -> list[McpToolDefinition]:
        return await asyncio.wait_for(
            self._list_tools_inner(server),
            timeout=float(server.timeout_seconds),
        )

    async def call_tool(
        self,
        server: McpServerConfig,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> str:
        return await asyncio.wait_for(
            self._call_tool_inner(server, tool_name, dict(arguments)),
            timeout=float(server.timeout_seconds),
        )

    async def _list_tools_inner(self, server: McpServerConfig) -> list[McpToolDefinition]:
        import mcp as mcp_pkg
        from mcp.client import sse as mcp_sse
        from mcp.client import streamable_http as mcp_streamable

        session_cls: Any = mcp_pkg.ClientSession
        headers = dict(server.headers) or None
        if server.transport == "sse":
            sse_fn: Any = mcp_sse.sse_client
            async with (
                sse_fn(
                    server.url,
                    headers=headers,
                    timeout=float(server.timeout_seconds),
                    sse_read_timeout=float(server.timeout_seconds),
                ) as streams,
                session_cls(streams[0], streams[1]) as session,
            ):
                await session.initialize()
                response = await session.list_tools()
                return _extract_tools(response, server)

        streamable_fn: Any = getattr(
            mcp_streamable,
            "streamable_http_client",
            getattr(mcp_streamable, "streamablehttp_client", None),
        )
        if streamable_fn is None:
            raise McpClientError("Installed MCP SDK lacks Streamable HTTP client support.")
        async with _open_streamable_http(streamable_fn, server) as streams:
            async with session_cls(streams[0], streams[1]) as session:
                await session.initialize()
                response = await session.list_tools()
                return _extract_tools(response, server)

    async def _call_tool_inner(
        self,
        server: McpServerConfig,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> str:
        import mcp as mcp_pkg
        from mcp.client import sse as mcp_sse
        from mcp.client import streamable_http as mcp_streamable

        session_cls: Any = mcp_pkg.ClientSession
        headers = dict(server.headers) or None
        if server.transport == "sse":
            sse_fn: Any = mcp_sse.sse_client
            async with (
                sse_fn(
                    server.url,
                    headers=headers,
                    timeout=float(server.timeout_seconds),
                    sse_read_timeout=float(server.timeout_seconds),
                ) as streams,
                session_cls(streams[0], streams[1]) as session,
            ):
                await session.initialize()
                result = await session.call_tool(tool_name, arguments=arguments)
                return _extract_call_result(result)

        streamable_fn: Any = getattr(
            mcp_streamable,
            "streamable_http_client",
            getattr(mcp_streamable, "streamablehttp_client", None),
        )
        if streamable_fn is None:
            raise McpClientError("Installed MCP SDK lacks Streamable HTTP client support.")
        async with _open_streamable_http(streamable_fn, server) as streams:
            async with session_cls(streams[0], streams[1]) as session:
                await session.initialize()
                result = await session.call_tool(tool_name, arguments=arguments)
                return _extract_call_result(result)


@asynccontextmanager
async def _open_streamable_http(
    streamable_fn: Any,
    server: McpServerConfig,
) -> AsyncGenerator[Any, None]:
    """Inject governed httpx.AsyncClient (headers, timeout, no redirects) into streamable HTTP."""
    params = inspect.signature(streamable_fn).parameters
    timeout = httpx.Timeout(float(server.timeout_seconds))
    headers = dict(server.headers)
    if "http_client" in params:
        async with httpx.AsyncClient(
            headers=headers,
            timeout=timeout,
            follow_redirects=False,
        ) as http_client:
            async with streamable_fn(server.url, http_client=http_client) as streams:
                yield streams
        return
    kwargs: dict[str, Any] = {}
    if "headers" in params and headers:
        kwargs["headers"] = headers
    if "timeout" in params:
        kwargs["timeout"] = float(server.timeout_seconds)
    async with streamable_fn(server.url, **kwargs) as streams:
        yield streams


def _extract_tools(response: Any, server: McpServerConfig) -> list[McpToolDefinition]:
    items = getattr(response, "tools", [])
    result: list[McpToolDefinition] = []
    for item in items:
        raw_schema = getattr(item, "inputSchema", None)
        schema: dict[str, Any] = (
            dict(cast(Mapping[str, Any], raw_schema))
            if isinstance(raw_schema, Mapping)
            else {"type": "object", "properties": {}}
        )
        result.append(
            McpToolDefinition(
                name=str(getattr(item, "name", "")),
                description=str(getattr(item, "description", "") or ""),
                input_schema=schema,
                server_id=server.server_id,
                server_name=server.name,
            )
        )
    return result


def _extract_call_result(result: Any) -> str:
    content = getattr(result, "content", None)
    if isinstance(content, list):
        parts: list[str] = []
        for block in cast(list[Any], content):
            text = getattr(block, "text", None)
            if isinstance(text, str):
                parts.append(text)
            else:
                parts.append(json.dumps(str(block), ensure_ascii=False))
        joined = "\n".join(parts)
        if getattr(result, "isError", False):
            raise McpClientError(f"MCP tool returned an error: {redact_text(joined[:400])}")
        return joined
    return str(result)


class GovernedMcpClient:
    """TTL-cached, retry-governed, fault-tolerant MCP orchestrator with collision namespacing."""

    def __init__(
        self,
        *,
        transport: McpTransport | None = None,
        allow_local_allowlist: Sequence[str] = (),
        discovery_cache_ttl_seconds: float = 30.0,
        resolver: HostnameResolver = default_hostname_resolver,
        monotonic_clock: Callable[[], float] = monotonic,
    ) -> None:
        self._transport: McpTransport = transport or OfficialMcpSdkTransport()
        self._allowlist = tuple(allow_local_allowlist)
        self._cache_ttl = discovery_cache_ttl_seconds
        self._resolver = resolver
        self._clock = monotonic_clock
        self._cache: dict[str, tuple[float, str, list[McpToolDefinition]]] = {}

    def invalidate_server(self, server_id: str) -> None:
        self._cache.pop(server_id, None)

    def clear_cache(self) -> None:
        self._cache.clear()

    async def discover_server_tools(
        self,
        server: McpServerConfig,
        *,
        bypass_cache: bool = False,
    ) -> list[McpToolDefinition]:
        await validate_mcp_url(
            server.url,
            allow_local_allowlist=self._allowlist,
            resolver=self._resolver,
        )
        fingerprint = _server_fingerprint(server)
        now = self._clock()
        if not bypass_cache and self._cache_ttl > 0:
            cached = self._cache.get(server.server_id)
            if cached is not None and cached[0] > now and cached[1] == fingerprint:
                return list(cached[2])

        tools = await self._run_with_retries(
            server=server,
            operation=lambda: self._transport.list_tools(server),
        )
        if self._cache_ttl > 0:
            self._cache[server.server_id] = (now + self._cache_ttl, fingerprint, list(tools))
        return tools

    async def discover_tools(
        self,
        servers: Sequence[McpServerConfig],
        *,
        reserved_names: Sequence[str] = (),
        bypass_cache: bool = False,
    ) -> McpDiscoveryResult:
        """Discover tools across enabled servers concurrently, degrading gracefully on outages."""
        if not servers:
            return McpDiscoveryResult(tools=(), warnings=())

        results = await asyncio.gather(
            *(self.discover_server_tools(srv, bypass_cache=bypass_cache) for srv in servers),
            return_exceptions=True,
        )

        discovered_pairs: list[tuple[McpServerConfig, McpToolDefinition]] = []
        warnings: list[str] = []
        for server, outcome in zip(servers, results, strict=True):
            if isinstance(outcome, BaseException):
                warnings.append(
                    f"MCP server '{server.name}' unavailable: {redact_text(str(outcome))[:200]}"
                )
                continue
            for tool in outcome:
                discovered_pairs.append((server, tool))

        resolved = resolve_tool_namespaces(discovered_pairs, reserved_names=reserved_names)
        return McpDiscoveryResult(tools=tuple(resolved), warnings=tuple(warnings))

    async def call_tool(
        self,
        resolved_tool: ResolvedMcpTool,
        arguments: Mapping[str, Any],
    ) -> str:
        await validate_mcp_url(
            resolved_tool.server.url,
            allow_local_allowlist=self._allowlist,
            resolver=self._resolver,
        )
        # Do NOT blindly retry tool invocations that may have non-idempotent side effects;
        # enforce strict per-call timeout only (retries apply solely to idempotent discovery).
        try:
            return await asyncio.wait_for(
                self._transport.call_tool(
                    resolved_tool.server,
                    resolved_tool.original_name,
                    arguments,
                ),
                timeout=float(resolved_tool.server.timeout_seconds),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise McpClientError(
                f"MCP tool '{resolved_tool.original_name}' on '{resolved_tool.server.name}' "
                f"failed: {redact_text(str(exc))}"
            ) from exc

    async def _run_with_retries(
        self,
        *,
        server: McpServerConfig,
        operation: Callable[[], Any],
    ) -> Any:
        attempts = max(1, server.retries + 1)
        last_error: Exception | None = None
        for attempt in range(attempts):
            try:
                return await asyncio.wait_for(
                    operation(),
                    timeout=float(server.timeout_seconds),
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                last_error = exc
                if attempt + 1 < attempts:
                    await asyncio.sleep(min(0.2 * (2**attempt), 2.0))
        raise McpClientError(
            f"MCP operation on '{server.name}' failed after {attempts} attempt(s): "
            f"{redact_text(str(last_error))}"
        ) from last_error


def resolve_tool_namespaces(
    entries: Sequence[tuple[McpServerConfig, McpToolDefinition]],
    *,
    reserved_names: Sequence[str] = (),
) -> list[ResolvedMcpTool]:
    """Expose bare tool names when unique, or deterministic mcp__<slug>__<name> on collisions."""
    reserved = set(reserved_names)
    counts: dict[str, int] = {}
    for _server, tool in entries:
        counts[tool.name] = counts.get(tool.name, 0) + 1

    used_names: set[str] = set(reserved)
    resolved: list[ResolvedMcpTool] = []
    for server, tool in entries:
        needs_namespace = tool.name in reserved or counts.get(tool.name, 0) > 1
        if not needs_namespace and tool.name not in used_names:
            exposed = tool.name
            namespaced = False
        else:
            slug = _slugify(server.name)
            candidate = f"mcp__{slug}__{tool.name}"
            if candidate in used_names:
                candidate = f"mcp__{slug}_{server.server_id[-6:]}__{tool.name}"
            exposed = candidate[:128]
            namespaced = True
        used_names.add(exposed)
        resolved.append(
            ResolvedMcpTool(
                exposed_name=exposed,
                original_name=tool.name,
                description=tool.description,
                input_schema=dict(tool.input_schema),
                server=server,
                namespaced=namespaced,
            )
        )
    return resolved


def _slugify(name: str) -> str:
    slug = _SLUG_RE.sub("_", name.strip().lower()).strip("_")
    return slug[:32] or "server"


def _server_fingerprint(server: McpServerConfig) -> str:
    raw = json.dumps(
        {
            "url": server.url,
            "transport": server.transport,
            "headers": sorted(server.headers.items()),
            "timeout": server.timeout_seconds,
            "retries": server.retries,
        },
        sort_keys=True,
    )
    return sha256(raw.encode("utf-8")).hexdigest()
