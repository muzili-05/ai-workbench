"""Authentication and session lifecycle endpoints."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from workbench.api.container import AppContainer
from workbench.api.dependencies import (
    get_authenticated_session,
    get_container,
    rate_limit,
)
from workbench.api.responses import success_response
from workbench.auth.repository import AuthSessionRecord, UserRecord
from workbench.auth.service import (
    MAX_DISPLAY_NAME_LENGTH,
    MAX_EMAIL_LENGTH,
    MAX_PASSWORD_LENGTH,
    AuthenticatedSession,
)

router = APIRouter(prefix="/auth", tags=["auth"])


class RegisterRequest(BaseModel):
    email: str = Field(min_length=3, max_length=MAX_EMAIL_LENGTH)
    password: str = Field(min_length=1, max_length=MAX_PASSWORD_LENGTH)
    displayName: str = Field(min_length=1, max_length=MAX_DISPLAY_NAME_LENGTH)


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=MAX_EMAIL_LENGTH)
    password: str = Field(min_length=1, max_length=MAX_PASSWORD_LENGTH)


@router.post("/register", dependencies=[Depends(rate_limit("auth:register"))])
async def register(
    request: Request,
    payload: RegisterRequest,
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    issued = await container.auth_service.register(
        email=payload.email,
        password=payload.password,
        display_name=payload.displayName,
    )
    return success_response(
        request,
        {
            "accessToken": issued.access_token,
            "tokenType": "Bearer",
            "expiresAt": issued.expires_at.isoformat(),
            "user": _user_payload(issued.user),
        },
        status_code=201,
    )


@router.post("/login", dependencies=[Depends(rate_limit("auth:login"))])
async def login(
    request: Request,
    payload: LoginRequest,
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    issued = await container.auth_service.login(
        email=payload.email,
        password=payload.password,
    )
    return success_response(
        request,
        {
            "accessToken": issued.access_token,
            "tokenType": "Bearer",
            "expiresAt": issued.expires_at.isoformat(),
            "user": _user_payload(issued.user),
        },
    )


@router.get("/me")
async def get_me(
    request: Request,
    auth: Annotated[AuthenticatedSession, Depends(get_authenticated_session)],
) -> object:
    return success_response(
        request,
        {
            "user": _user_payload(auth.user),
            "session": _session_payload(auth.session, current_session_id=auth.session.id),
        },
    )


@router.get("/sessions")
async def list_sessions(
    request: Request,
    auth: Annotated[AuthenticatedSession, Depends(get_authenticated_session)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    sessions = await container.auth_service.list_active_sessions(owner_user_id=auth.user.id)
    return success_response(
        request,
        {
            "items": [
                _session_payload(item, current_session_id=auth.session.id) for item in sessions
            ]
        },
    )


@router.post("/logout")
async def logout(
    request: Request,
    auth: Annotated[AuthenticatedSession, Depends(get_authenticated_session)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    revoked = await container.auth_service.logout(
        session_id=auth.session.id,
        owner_user_id=auth.user.id,
    )
    return success_response(request, {"revoked": revoked, "revokedCount": 1 if revoked else 0})


@router.post("/logout-all")
async def logout_all(
    request: Request,
    auth: Annotated[AuthenticatedSession, Depends(get_authenticated_session)],
    container: Annotated[AppContainer, Depends(get_container)],
) -> object:
    count = await container.auth_service.logout_all(owner_user_id=auth.user.id)
    return success_response(request, {"revoked": count > 0, "revokedCount": count})


def _user_payload(user: UserRecord) -> dict[str, str]:
    return {
        "id": user.id,
        "email": user.email,
        "displayName": user.display_name,
        "createdAt": user.created_at.isoformat(),
    }


def _session_payload(
    session: AuthSessionRecord, *, current_session_id: str
) -> dict[str, object]:
    return {
        "id": session.id,
        "createdAt": session.created_at.isoformat(),
        "lastSeenAt": session.last_seen_at.isoformat(),
        "expiresAt": session.expires_at.isoformat(),
        "current": session.id == current_session_id,
    }
