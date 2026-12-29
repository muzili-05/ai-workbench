"""Owner-scoped MCP connection management and health/tool discovery endpoints."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from workbench.api.container import AppContainer
from workbench.api.dependencies import get_container, get_current_user, rate_limit
from workbench.api.responses import success_response
from workbench.auth.repository import UserRecord
from workbench.mcp.repository import McpConnectionRecord

router = APIRouter(prefix="/mcp/connections", tags=["mcp"])


class McpConnectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    transport: str = Field(default="sse", max_length=32)
    url: str = Field(min_length=1, max_length=512)
    headers: dict[str, str] | None = None
    enabled: bool = True
    timeoutSeconds: int = Field(default=15, ge=1, le=300)
    retries: int = Field(default=1, ge=0, le=5)


@router.get("")
async def list_mcp_connections(
    request: Request,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    items = await container.mcp_service.list_connections(owner_user_id=user.id)
    return success_response(request, {"items": [_connection_payload(item) for item in items]})


@router.post("")
async def create_mcp_connection(
    request: Request,
    body: McpConnectionRequest,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    created = await container.mcp_service.create_connection(
        owner_user_id=user.id,
        name=body.name,
        transport=body.transport,
        url=body.url,
        headers=body.headers or {},
        enabled=body.enabled,
        timeout_seconds=body.timeoutSeconds,
        retries=body.retries,
    )
    return success_response(request, _connection_payload(created), status_code=201)


@router.post("/{connection_id}:check", dependencies=[Depends(rate_limit("mcp:check"))])
async def check_mcp_connection(
    request: Request,
    connection_id: str,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    updated, tools = await container.mcp_service.check_connection(
        owner_user_id=user.id,
        connection_id=connection_id,
    )
    return success_response(
        request,
        {
            "connection": _connection_payload(updated),
            "ok": bool(updated.last_check_ok),
            "tools": [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "inputSchema": tool.input_schema,
                }
                for tool in tools
            ],
            "error": updated.last_check_error,
        },
    )


@router.get("/{connection_id}")
async def get_mcp_connection(
    request: Request,
    connection_id: str,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    record = await container.mcp_service.get_connection(
        owner_user_id=user.id,
        connection_id=connection_id,
    )
    return success_response(request, _connection_payload(record))


@router.put("/{connection_id}")
async def update_mcp_connection(
    request: Request,
    connection_id: str,
    body: McpConnectionRequest,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    updated = await container.mcp_service.update_connection(
        owner_user_id=user.id,
        connection_id=connection_id,
        name=body.name,
        transport=body.transport,
        url=body.url,
        headers=body.headers,
        enabled=body.enabled,
        timeout_seconds=body.timeoutSeconds,
        retries=body.retries,
    )
    return success_response(request, _connection_payload(updated))


@router.delete("/{connection_id}")
async def delete_mcp_connection(
    request: Request,
    connection_id: str,
    user: Annotated[UserRecord, Depends(get_current_user)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    await container.mcp_service.delete_connection(
        owner_user_id=user.id,
        connection_id=connection_id,
    )
    return success_response(request, {"deleted": True, "connectionId": connection_id})


def _connection_payload(record: McpConnectionRecord) -> dict[str, Any]:
    """Serialize MCP connection while NEVER exposing secret header values."""
    return {
        "id": record.id,
        "name": record.name,
        "transport": record.transport,
        "url": record.url,
        "headerKeys": sorted(record.headers.keys()),
        "enabled": record.enabled,
        "timeoutSeconds": record.timeout_seconds,
        "retries": record.retries,
        "lastCheckOk": record.last_check_ok,
        "lastCheckError": record.last_check_error,
        "lastCheckAt": (
            record.last_check_at.isoformat() if record.last_check_at is not None else None
        ),
        "discoveredTools": record.discovered_tools,
        "createdAt": record.created_at.isoformat(),
        "updatedAt": record.updated_at.isoformat(),
    }
