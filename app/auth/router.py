"""Authentication endpoints.

Tokens: a short-lived access JWT (sent as `Authorization: Bearer`) plus a rotating,
single-use refresh token, delivered as an httpOnly cookie to browsers or in the body to
native clients that ask for it. See app/auth/sessions.py for rotation and reuse detection.
"""

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response, status

from app.api.deps import (
    AuthContextDep,
    OptionalAuthContextDep,
    RateLimiterDep,
    SessionDep,
    SettingsDep,
    client_ip,
    require_trusted_origin,
)
from app.auth import service
from app.auth.schemas import (
    LoginRequest,
    RefreshRequest,
    RefreshTransport,
    RegisterRequest,
    SessionRead,
    TokenResponse,
)
from app.auth.sessions import AuthSessions, InvalidRefreshToken, IssuedTokens
from app.core.config import Settings
from app.core.db import utcnow
from app.users.schemas import UserRead

router = APIRouter(prefix="/auth", tags=["auth"], dependencies=[Depends(require_trusted_origin)])

WINDOW_S = 15 * 60
LOGIN_PER_IP, LOGIN_PER_EMAIL = 30, 10
REGISTER_PER_IP = 10
REFRESH_PER_IP = 120


# ----------------------------------------------------------------------------- cookies
def _cookie_path(settings: Settings) -> str:
    return f"{settings.api_v1_prefix}/auth"  # never sent to the rest of the API


def _set_refresh_cookie(response: Response, settings: Settings, token: str, exp: datetime) -> None:
    response.set_cookie(
        settings.refresh_cookie_name,
        token,
        max_age=max(0, int((exp - utcnow()).total_seconds())),
        path=_cookie_path(settings),
        domain=settings.cookie_domain,
        secure=settings.cookie_secure,
        httponly=True,
        samesite=settings.cookie_samesite,
    )


def _clear_refresh_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(
        settings.refresh_cookie_name,
        path=_cookie_path(settings),
        domain=settings.cookie_domain,
        secure=settings.cookie_secure,
        httponly=True,
        samesite=settings.cookie_samesite,
    )


def _clear_cookie_headers(settings: Settings) -> dict[str, str]:
    """Set-Cookie header clearing the refresh cookie, for error responses (FastAPI drops
    the injected Response when an HTTPException is raised)."""
    tmp = Response()
    _clear_refresh_cookie(tmp, settings)
    return {"set-cookie": tmp.headers["set-cookie"]}


def _respond(
    response: Response, settings: Settings, tokens: IssuedTokens, transport: RefreshTransport
) -> TokenResponse:
    if transport == "cookie":
        _set_refresh_cookie(response, settings, tokens.refresh_token, tokens.refresh_expires_at)
    return TokenResponse(
        access_token=tokens.access_token,
        expires_in=settings.access_token_ttl_minutes * 60,
        refresh_token=tokens.refresh_token if transport == "body" else None,
        refresh_expires_at=tokens.refresh_expires_at,
    )


def _presented_refresh_token(
    request: Request, settings: Settings, body: RefreshRequest | None
) -> tuple[str | None, RefreshTransport]:
    if body is not None and body.refresh_token:
        return body.refresh_token, "body"
    return request.cookies.get(settings.refresh_cookie_name), "cookie"


# ----------------------------------------------------------------------------- endpoints
@router.post("/register", response_model=UserRead, status_code=status.HTTP_201_CREATED)
async def register(
    body: RegisterRequest,
    request: Request,
    db: SessionDep,
    settings: SettingsDep,
    limiter: RateLimiterDep,
) -> UserRead:
    await limiter.enforce(
        "register:ip", client_ip(request), limit=REGISTER_PER_IP, window_s=WINDOW_S * 4
    )
    try:
        user = await service.register(
            db,
            settings,
            email=body.email,
            password=body.password,
            display_name=body.display_name,
        )
    except service.RegistrationClosed as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Registration is closed") from exc
    except service.EmailTaken as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "Email already registered") from exc
    return UserRead.model_validate(user)


@router.post("/login", response_model=TokenResponse)
async def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    db: SessionDep,
    settings: SettingsDep,
    limiter: RateLimiterDep,
) -> TokenResponse:
    ip = client_ip(request)
    await limiter.enforce("login:ip", ip, limit=LOGIN_PER_IP, window_s=WINDOW_S)
    await limiter.enforce(
        "login:email", service.normalize_email(body.email), limit=LOGIN_PER_EMAIL, window_s=WINDOW_S
    )
    user = await service.authenticate(db, email=body.email, password=body.password)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid email or password")
    tokens = await AuthSessions(db, settings).start(
        user, user_agent=request.headers.get("user-agent"), ip=ip
    )
    return _respond(response, settings, tokens, body.refresh_token_transport)


@router.post(
    "/refresh",
    response_model=TokenResponse,
    responses={401: {"description": "Refresh token missing, invalid, expired or reused"}},
)
async def refresh(
    request: Request,
    response: Response,
    db: SessionDep,
    settings: SettingsDep,
    limiter: RateLimiterDep,
    body: Annotated[RefreshRequest | None, Body()] = None,
) -> TokenResponse:
    """Exchange a refresh token for a new access token **and a new refresh token**.

    Each refresh token works once. Presenting a used one revokes the whole session, so a
    client must never send two refreshes in parallel (serialize them, e.g. one in-flight
    promise shared across tabs).
    """
    await limiter.enforce("refresh:ip", client_ip(request), limit=REFRESH_PER_IP, window_s=WINDOW_S)
    raw, transport = _presented_refresh_token(request, settings, body)
    if not raw:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "No refresh token")
    try:
        tokens = await AuthSessions(db, settings).rotate(raw)
    except InvalidRefreshToken as exc:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Invalid refresh token",
            headers=_clear_cookie_headers(settings) if transport == "cookie" else None,
        ) from exc
    return _respond(response, settings, tokens, transport)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    request: Request,
    response: Response,
    db: SessionDep,
    settings: SettingsDep,
    ctx: OptionalAuthContextDep,
    body: Annotated[RefreshRequest | None, Body()] = None,
) -> None:
    """End this device's session. Works with the refresh token (cookie or body) or the
    access token; always succeeds and clears the cookie."""
    sessions = AuthSessions(db, settings)
    raw, _ = _presented_refresh_token(request, settings, body)
    target = await sessions.session_for_refresh_token(raw) if raw else None
    if target is None and ctx is not None:
        target = (ctx.session_id, ctx.user.id)
    if target is not None:
        await sessions.revoke(target[0], target[1], "logout")
    _clear_refresh_cookie(response, settings)


@router.post("/logout-all", status_code=status.HTTP_204_NO_CONTENT)
async def logout_all(
    ctx: AuthContextDep, response: Response, db: SessionDep, settings: SettingsDep
) -> None:
    """End every session of the current user, on every device (this one included)."""
    await AuthSessions(db, settings).revoke_all(ctx.user.id, "logout_all")
    _clear_refresh_cookie(response, settings)


@router.get("/sessions", response_model=list[SessionRead])
async def list_sessions(
    ctx: AuthContextDep, db: SessionDep, settings: SettingsDep
) -> list[SessionRead]:
    """Active sessions (devices) of the current user."""
    rows = await AuthSessions(db, settings).list_active(ctx.user.id)
    return [
        SessionRead(
            id=s.id,
            created_at=s.created_at,
            last_used_at=s.last_used_at,
            expires_at=s.expires_at,
            user_agent=s.user_agent,
            ip=s.ip,
            current=s.id == ctx.session_id,
        )
        for s in rows
    ]


@router.delete("/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_session(
    session_id: uuid.UUID, ctx: AuthContextDep, db: SessionDep, settings: SettingsDep
) -> None:
    """Log out one specific device of the current user."""
    if not await AuthSessions(db, settings).revoke(session_id, ctx.user.id, "revoked_by_user"):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
