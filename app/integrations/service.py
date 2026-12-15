"""Provider account links (OAuth) and credential handling."""

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import utcnow
from app.core.scoping import UserScopedRepository
from app.core.security import TokenCipher
from app.ingestion.adapters.strava.client import StravaAuthError, StravaClient, StravaTokens
from app.ingestion.domain import Source
from app.integrations.models import ProviderConnection

REFRESH_MARGIN = timedelta(minutes=5)


class AccountAlreadyLinked(Exception):
    pass


class ProviderConnectionRepository(UserScopedRepository[ProviderConnection]):
    model = ProviderConnection

    async def get_for(self, provider: Source) -> ProviderConnection | None:
        stmt = self.select().where(ProviderConnection.provider == provider.value)
        conn: ProviderConnection | None = (await self.session.execute(stmt)).scalar_one_or_none()
        return conn

    async def list_all(self) -> list[ProviderConnection]:
        return list((await self.session.execute(self.select())).scalars())


class StravaConnectionService:
    def __init__(
        self, repo: ProviderConnectionRepository, client: StravaClient, cipher: TokenCipher
    ) -> None:
        self._repo = repo
        self._client = client
        self._cipher = cipher

    @property
    def _session(self) -> AsyncSession:
        return self._repo.session

    async def connect(self, code: str) -> ProviderConnection:
        tokens = await self._client.exchange_code(code)
        if tokens.athlete_id is None:
            raise StravaAuthError("Strava did not return an athlete id")

        # Is this Strava athlete already linked to a *different* user? (Not a per-user
        # read: the uniqueness check is global by nature.)
        owner = (
            await self._session.execute(
                select(ProviderConnection.user_id).where(
                    ProviderConnection.provider == Source.STRAVA.value,
                    ProviderConnection.provider_account_id == tokens.athlete_id,
                )
            )
        ).scalar_one_or_none()
        if owner is not None and owner != self._repo.user_id:
            raise AccountAlreadyLinked("this Strava account is linked to another user")

        conn = await self._repo.get_for(Source.STRAVA)
        if conn is None:
            conn = self._repo.add(
                ProviderConnection(
                    user_id=self._repo.user_id,
                    provider=Source.STRAVA.value,
                    provider_account_id=tokens.athlete_id,
                    access_token_enc="",
                    refresh_token_enc="",
                    expires_at=tokens.expires_at,
                )
            )
        conn.provider_account_id = tokens.athlete_id
        self._store_tokens(conn, tokens)
        await self._session.flush()
        return conn

    async def access_token(self) -> str:
        """A valid access token for the user, refreshing (and persisting) it when close to
        expiry. Used by `StravaSource` as its `AccessTokenProvider`."""
        conn = await self._repo.get_for(Source.STRAVA)
        if conn is None:
            raise StravaAuthError("Strava is not connected for this user")
        if conn.expires_at - REFRESH_MARGIN > utcnow():
            return self._cipher.decrypt(conn.access_token_enc)
        tokens = await self._client.refresh(self._cipher.decrypt(conn.refresh_token_enc))
        self._store_tokens(conn, tokens)
        # Commit right away: Strava invalidates the old refresh token once a new one is
        # issued, so losing this write (e.g. the job failing later) would orphan the link.
        await self._session.commit()
        return tokens.access_token

    def _store_tokens(self, conn: ProviderConnection, tokens: StravaTokens) -> None:
        conn.access_token_enc = self._cipher.encrypt(tokens.access_token)
        conn.refresh_token_enc = self._cipher.encrypt(tokens.refresh_token)
        conn.expires_at = tokens.expires_at
