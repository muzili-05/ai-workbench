"""FastAPI dependencies for container access, bearer auth, and rate limiting."""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, cast

from fastapi import Depends, Header, Request

from workbench.api.container import AppContainer
from workbench.auth.repository import UserRecord
from workbench.auth.service import AuthenticatedSession
from workbench.errors import AppError


def get_container(request: Request) -> AppContainer:
    return cast(AppContainer, request.app.state.container)


async def get_authenticated_session(
    container: Annotated[AppContainer, Depends(get_container)],
    authorization: Annotated[str | None, Header()] = None,
) -> AuthenticatedSession:
    if authorization is None:
        raise AppError("AUTH_UNAUTHENTICATED")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise AppError("AUTH_UNAUTHENTICATED")
    return await container.auth_service.authenticate_token(token.strip())


async def get_current_user(
    auth: Annotated[AuthenticatedSession, Depends(get_authenticated_session)],
) -> UserRecord:
    return auth.user


def rate_limit(scope: str) -> Callable[[Request, AppContainer], None]:
    def _dependency(
        request: Request,
        container: Annotated[AppContainer, Depends(get_container)],
    ) -> None:
        client_host = request.client.host if request.client is not None else "unknown"
        container.rate_limiter.check(f"{scope}:{client_host}")

    return _dependency
