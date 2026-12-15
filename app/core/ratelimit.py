"""Fixed-window rate limiting in Redis (brute-force protection for auth endpoints).

Fails open: if Redis is unavailable the request is allowed and the error logged, so an
outage of the limiter cannot lock every user out.
"""

import logging
from typing import Any, Protocol

from fastapi import HTTPException, status
from redis.exceptions import RedisError

log = logging.getLogger(__name__)

# INCR + set TTL on first hit, atomically (a crash between two separate commands could
# leave a counter without expiry, locking the key forever).
_HIT_SCRIPT = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then
  redis.call('EXPIRE', KEYS[1], ARGV[1])
end
return count
"""


class EvalRedis(Protocol):
    # redis.asyncio returns an awaitable (its stubs are shared with the sync client).
    def eval(self, script: str, numkeys: int, *keys_and_args: Any) -> Any: ...


class RateLimiter:
    def __init__(self, redis: EvalRedis, prefix: str = "rl") -> None:
        self._redis = redis
        self._prefix = prefix

    async def allow(self, bucket: str, key: str, *, limit: int, window_s: int) -> bool:
        try:
            count = await self._redis.eval(
                _HIT_SCRIPT, 1, f"{self._prefix}:{bucket}:{key}", str(window_s)
            )
        except (RedisError, OSError):
            log.exception("rate limiter unavailable; allowing request")
            return True
        return int(count) <= limit

    async def enforce(self, bucket: str, key: str, *, limit: int, window_s: int) -> None:
        if not await self.allow(bucket, key, limit=limit, window_s=window_s):
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                "Too many attempts; try again later",
                headers={"Retry-After": str(window_s)},
            )
