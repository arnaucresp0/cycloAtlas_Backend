"""FastAPI dependencies shared by all routers."""

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Annotated

from arq.connections import ArqRedis
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models import AuthSession
from app.core.config import Settings, get_settings
from app.core.db import utcnow
from app.core.ratelimit import RateLimiter
from app.core.security import InvalidTokenError, decode_access_token
from app.ingestion.adapters.registry import SourceFactory
from app.users.models import User

_bearer = HTTPBearer(auto_error=False, description="Access token from /api/v1/auth/login")


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    async with request.app.state.sessionmaker() as session:
        yield session


def get_redis(request: Request) -> ArqRedis:
    redis: ArqRedis = request.app.state.redis
    return redis


def get_source_factory(request: Request) -> SourceFactory:
    sources: SourceFactory = request.app.state.sources
    return sources


def get_rate_limiter(redis: Annotated[ArqRedis, Depends(get_redis)]) -> RateLimiter:
    return RateLimiter(redis)


SettingsDep = Annotated[Settings, Depends(get_settings)]
SessionDep = Annotated[AsyncSession, Depends(get_session)]
RedisDep = Annotated[ArqRedis, Depends(get_redis)]
SourcesDep = Annotated[SourceFactory, Depends(get_source_factory)]
RateLimiterDep = Annotated[RateLimiter, Depends(get_rate_limiter)]


@dataclass(frozen=True, slots=True)
class AuthContext:
    user: User
    session_id: uuid.UUID


async def _resolve(db: AsyncSession, settings: Settings, token: str) -> AuthContext | None:
    try:
        claims = decode_access_token(settings, token)
    except InvalidTokenError:
        return None
    # A valid signature is not enough: the login session must still be live, so logout
    # and "log out everywhere" take effect immediately, not when the token expires.
    user = (
        await db.execute(
            select(User)
            .join(AuthSession, AuthSession.user_id == User.id)
            .where(
                User.id == claims.user_id,
                User.is_active.is_(True),
                AuthSession.id == claims.session_id,
                AuthSession.revoked_at.is_(None),
                AuthSession.expires_at > utcnow(),
            )
        )
    ).scalar_one_or_none()
    return AuthContext(user, claims.session_id) if user is not None else None


async def get_auth_context(
    db: SessionDep,
    settings: SettingsDep,
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> AuthContext:
    ctx = await _resolve(db, settings, creds.credentials) if creds else None
    if ctx is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return ctx


async def get_optional_auth_context(
    db: SessionDep,
    settings: SettingsDep,
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> AuthContext | None:
    return await _resolve(db, settings, creds.credentials) if creds else None


async def get_current_user(ctx: Annotated[AuthContext, Depends(get_auth_context)]) -> User:
    return ctx.user


AuthContextDep = Annotated[AuthContext, Depends(get_auth_context)]
OptionalAuthContextDep = Annotated[AuthContext | None, Depends(get_optional_auth_context)]
CurrentUser = Annotated[User, Depends(get_current_user)]


def require_trusted_origin(request: Request, settings: SettingsDep) -> None:
    """CSRF defence for endpoints that read the refresh cookie (on top of SameSite).

    Browsers always send `Origin` on cross-origin POSTs; if present it must be one of our
    frontends. Non-browser clients (no Origin) are unaffected; they use the body transport.
    """
    origin = request.headers.get("origin")
    if origin is not None and origin not in settings.cors_origins:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Origin not allowed")


def client_ip(request: Request) -> str:
    # Behind a reverse proxy, uvicorn --proxy-headers sets this from X-Forwarded-For, but
    # only for proxies listed in FORWARDED_ALLOW_IPS, so clients cannot spoof it.
    return request.client.host if request.client else "unknown"
