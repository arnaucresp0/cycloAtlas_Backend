"""Security logic of the auth layer that does not need a database."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import HTTPException
from redis.exceptions import ConnectionError as RedisConnectionError
from starlette.requests import Request

from app.api.deps import require_trusted_origin
from app.auth.sessions import RefreshDecision, RefreshState, evaluate_refresh
from app.core.config import Settings
from app.core.ratelimit import RateLimiter

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
LATER = NOW + timedelta(days=1)
EARLIER = NOW - timedelta(seconds=1)


def _state(**kw: Any) -> RefreshState:
    base = {
        "token_used": False,
        "token_expires_at": LATER,
        "session_revoked": False,
        "session_expires_at": LATER,
    }
    return RefreshState(**(base | kw))


class TestRefreshDecision:
    def test_fresh_token_rotates(self) -> None:
        assert evaluate_refresh(_state(), NOW) is RefreshDecision.ROTATE

    def test_used_token_is_reuse(self) -> None:
        assert evaluate_refresh(_state(token_used=True), NOW) is RefreshDecision.REUSE_DETECTED

    @pytest.mark.parametrize(
        "kw",
        [
            {"token_expires_at": EARLIER},
            {"token_expires_at": NOW},
            {"session_revoked": True},
            {"session_expires_at": EARLIER},
            # once the session is dead, a replay is simply rejected
            {"session_revoked": True, "token_used": True},
        ],
    )
    def test_rejections(self, kw: dict[str, Any]) -> None:
        assert evaluate_refresh(_state(**kw), NOW) is RefreshDecision.REJECT


class FakeRedis:
    def __init__(self, fail: bool = False) -> None:
        self.counts: dict[str, int] = {}
        self.ttls: dict[str, int] = {}
        self.fail = fail

    async def eval(self, script: str, numkeys: int, *args: Any) -> int:
        if self.fail:
            raise RedisConnectionError("down")
        key, window = args[0], int(args[1])
        self.counts[key] = self.counts.get(key, 0) + 1
        if self.counts[key] == 1:
            self.ttls[key] = window
        return self.counts[key]


class TestRateLimiter:
    async def test_blocks_after_limit_and_sets_ttl_once(self) -> None:
        redis = FakeRedis()
        rl = RateLimiter(redis)
        results = [await rl.allow("login:ip", "1.2.3.4", limit=3, window_s=900) for _ in range(5)]
        assert results == [True, True, True, False, False]
        assert redis.ttls == {"rl:login:ip:1.2.3.4": 900}

    async def test_keys_are_independent(self) -> None:
        rl = RateLimiter(FakeRedis())
        assert await rl.allow("login:email", "a@x", limit=1, window_s=60)
        assert await rl.allow("login:email", "b@x", limit=1, window_s=60)
        assert not await rl.allow("login:email", "a@x", limit=1, window_s=60)

    async def test_enforce_raises_429_with_retry_after(self) -> None:
        rl = RateLimiter(FakeRedis())
        await rl.enforce("b", "k", limit=1, window_s=60)
        with pytest.raises(HTTPException) as info:
            await rl.enforce("b", "k", limit=1, window_s=60)
        assert info.value.status_code == 429
        assert info.value.headers == {"Retry-After": "60"}

    async def test_fails_open_when_redis_is_down(self) -> None:
        assert await RateLimiter(FakeRedis(fail=True)).allow("b", "k", limit=0, window_s=60)


def _request(origin: str | None) -> Request:
    headers = [(b"origin", origin.encode())] if origin else []
    return Request({"type": "http", "method": "POST", "path": "/", "headers": headers})


class TestOriginCheck:
    settings = Settings(cors_origins=["https://app.example.com"])

    def test_allowed_origin_and_non_browser_clients_pass(self) -> None:
        require_trusted_origin(_request("https://app.example.com"), self.settings)
        require_trusted_origin(_request(None), self.settings)

    def test_foreign_origin_is_rejected(self) -> None:
        with pytest.raises(HTTPException) as info:
            require_trusted_origin(_request("https://evil.example"), self.settings)
        assert info.value.status_code == 403


class TestSettingsGuards:
    def test_wildcard_cors_is_refused(self) -> None:
        with pytest.raises(ValueError, match="CORS_ORIGINS"):
            Settings(cors_origins=["*"])

    def test_samesite_none_requires_secure(self) -> None:
        with pytest.raises(ValueError, match="COOKIE_SECURE"):
            Settings(cookie_samesite="none", cookie_secure=False)

    def test_production_requires_secure_cookie_and_real_secret(self) -> None:
        with pytest.raises(ValueError, match="JWT_SECRET"):
            Settings(environment="production")
        with pytest.raises(ValueError, match="COOKIE_SECURE"):
            Settings(environment="production", jwt_secret="s" * 40, cookie_secure=False)  # type: ignore[arg-type]
        Settings(environment="production", jwt_secret="s" * 40)  # type: ignore[arg-type]
