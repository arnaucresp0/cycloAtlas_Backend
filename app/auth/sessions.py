"""Login sessions and refresh-token rotation with reuse detection.

Flow:
- login  -> new AuthSession + refresh token #1 + access token (sid = session id)
- refresh(#n) -> #n marked used, #n+1 issued in the same session, new access token
- refresh(#k) where #k was already used -> someone replayed a token: either an attacker
  or the legitimate client holds a stolen copy. We cannot tell which, so the whole session
  is revoked and both have to log in again.
"""

import enum
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models import AuthSession, RefreshToken
from app.core.config import Settings
from app.core.db import utcnow
from app.core.security import create_access_token, hash_refresh_token, new_refresh_token
from app.users.models import User

log = logging.getLogger(__name__)


class InvalidRefreshToken(Exception):
    pass


class RefreshDecision(enum.Enum):
    ROTATE = "rotate"
    REJECT = "reject"
    REUSE_DETECTED = "reuse_detected"


@dataclass(frozen=True, slots=True)
class RefreshState:
    token_used: bool
    token_expires_at: datetime
    session_revoked: bool
    session_expires_at: datetime


def evaluate_refresh(state: RefreshState, now: datetime) -> RefreshDecision:
    """Pure decision for a presented refresh token (unit-tested on its own)."""
    if state.session_revoked or state.session_expires_at <= now:
        return RefreshDecision.REJECT
    if state.token_used:
        return RefreshDecision.REUSE_DETECTED
    if state.token_expires_at <= now:
        return RefreshDecision.REJECT
    return RefreshDecision.ROTATE


@dataclass(frozen=True, slots=True)
class IssuedTokens:
    access_token: str
    refresh_token: str
    refresh_expires_at: datetime
    session_id: uuid.UUID
    user_id: uuid.UUID


class AuthSessions:
    def __init__(self, db: AsyncSession, settings: Settings) -> None:
        self._db = db
        self._settings = settings

    async def start(self, user: User, *, user_agent: str | None, ip: str | None) -> IssuedTokens:
        now = utcnow()
        auth_session = AuthSession(
            id=uuid.uuid4(),
            user_id=user.id,
            expires_at=now + timedelta(days=self._settings.session_max_age_days),
            last_used_at=now,
            user_agent=(user_agent or "")[:255] or None,
            ip=ip,
        )
        self._db.add(auth_session)
        tokens = self._issue(auth_session, now)
        await self._db.commit()
        return tokens

    async def rotate(self, raw_token: str) -> IssuedTokens:
        now = utcnow()
        # Unscoped by necessity: the token is what identifies the user here.
        row = (
            await self._db.execute(
                select(RefreshToken, AuthSession, User)
                .join(AuthSession, RefreshToken.session_id == AuthSession.id)
                .join(User, AuthSession.user_id == User.id)
                .where(RefreshToken.token_hash == hash_refresh_token(raw_token))
            )
        ).one_or_none()
        if row is None:
            raise InvalidRefreshToken
        token, auth_session, user = row
        # Plain values: ORM objects expire on rollback and must not be touched afterwards.
        sid, uid = auth_session.id, auth_session.user_id

        decision = evaluate_refresh(
            RefreshState(
                token_used=token.used_at is not None,
                token_expires_at=token.expires_at,
                session_revoked=auth_session.revoked_at is not None,
                session_expires_at=auth_session.expires_at,
            ),
            now,
        )
        if decision is RefreshDecision.REUSE_DETECTED:
            await self._revoke_for_reuse(sid, uid)
            raise InvalidRefreshToken
        if decision is RefreshDecision.REJECT:
            raise InvalidRefreshToken
        if not user.is_active:
            await self.revoke(sid, uid, "user_inactive")
            raise InvalidRefreshToken

        # Consume atomically: of two concurrent requests with the same token only one can
        # win; the loser is a replay and is handled as reuse.
        consumed = (
            await self._db.execute(
                update(RefreshToken)
                .where(RefreshToken.id == token.id, RefreshToken.used_at.is_(None))
                .values(used_at=now)
                .returning(RefreshToken.id)
            )
        ).scalar_one_or_none()
        if consumed is None:
            await self._db.rollback()
            await self._revoke_for_reuse(sid, uid)
            raise InvalidRefreshToken

        auth_session.last_used_at = now
        tokens = self._issue(auth_session, now)
        await self._db.commit()
        return tokens

    async def session_for_refresh_token(self, raw_token: str) -> tuple[uuid.UUID, uuid.UUID] | None:
        """(session_id, user_id) a refresh token belongs to, used or not. For logout."""
        row = (
            await self._db.execute(
                select(AuthSession.id, AuthSession.user_id)
                .join(RefreshToken, RefreshToken.session_id == AuthSession.id)
                .where(RefreshToken.token_hash == hash_refresh_token(raw_token))
            )
        ).one_or_none()
        return (row[0], row[1]) if row else None

    async def revoke(self, session_id: uuid.UUID, user_id: uuid.UUID, reason: str) -> bool:
        res = await self._db.execute(
            update(AuthSession)
            .where(
                AuthSession.id == session_id,
                AuthSession.user_id == user_id,
                AuthSession.revoked_at.is_(None),
            )
            .values(revoked_at=utcnow(), revoked_reason=reason)
            .returning(AuthSession.id)
        )
        revoked = res.scalar_one_or_none() is not None
        await self._db.commit()
        return revoked

    async def revoke_all(self, user_id: uuid.UUID, reason: str) -> None:
        await self._db.execute(
            update(AuthSession)
            .where(AuthSession.user_id == user_id, AuthSession.revoked_at.is_(None))
            .values(revoked_at=utcnow(), revoked_reason=reason)
        )
        await self._db.commit()

    async def list_active(self, user_id: uuid.UUID) -> list[AuthSession]:
        stmt = (
            select(AuthSession)
            .where(
                AuthSession.user_id == user_id,
                AuthSession.revoked_at.is_(None),
                AuthSession.expires_at > utcnow(),
            )
            .order_by(AuthSession.last_used_at.desc())
        )
        return list((await self._db.execute(stmt)).scalars())

    def _issue(self, auth_session: AuthSession, now: datetime) -> IssuedTokens:
        raw = new_refresh_token()
        expires = min(
            now + timedelta(days=self._settings.refresh_token_ttl_days), auth_session.expires_at
        )
        self._db.add(
            RefreshToken(
                session_id=auth_session.id, token_hash=hash_refresh_token(raw), expires_at=expires
            )
        )
        return IssuedTokens(
            access_token=create_access_token(self._settings, auth_session.user_id, auth_session.id),
            refresh_token=raw,
            refresh_expires_at=expires,
            session_id=auth_session.id,
            user_id=auth_session.user_id,
        )

    async def _revoke_for_reuse(self, session_id: uuid.UUID, user_id: uuid.UUID) -> None:
        log.warning(
            "refresh token reuse detected; revoking session %s of user %s", session_id, user_id
        )
        await self.revoke(session_id, user_id, "refresh_token_reuse")


async def purge_expired_unscoped(db: AsyncSession, *, keep_revoked_days: int = 7) -> int:
    """Delete ended sessions (their refresh tokens cascade). Run periodically by the worker."""
    now = utcnow()
    res = await db.execute(
        delete(AuthSession)
        .where(
            or_(
                AuthSession.expires_at < now,
                AuthSession.revoked_at < now - timedelta(days=keep_revoked_days),
            )
        )
        .returning(AuthSession.id)
    )
    count = len(res.all())
    await db.commit()
    return count
