"""Rate limits and the one-turn-at-a-time lock for the chat endpoint, kept in Redis.

Rate limits are fixed windows: a counter per key and window that expires with the window.
If Redis is unavailable, both checks let the request through (logged): chat keeps working
without these protections rather than stopping.
"""

import logging
import time

import redis.asyncio as redis

logger = logging.getLogger(__name__)


class ChatGuard:
    def __init__(self, client: redis.Redis, prefix: str = "chat:"):
        self._client = client
        self._prefix = prefix

    async def allow(self, key: str, limit: int, window_seconds: int) -> bool:
        """Count one request against `key`; False once the window's limit is passed."""
        window = int(time.time()) // window_seconds
        name = f"{self._prefix}rate:{key}:{window}"
        try:
            async with self._client.pipeline(transaction=True) as pipe:
                pipe.incr(name)
                pipe.expire(name, window_seconds)
                count, _ = await pipe.execute()
        except redis.RedisError:
            logger.warning("Rate limit check failed; allowing %s", key, exc_info=True)
            return True
        return int(count) <= limit

    async def lock(self, key: str, ttl_seconds: int) -> bool:
        """Take the lock unless someone holds it. It expires after `ttl_seconds` in case
        the holder dies."""
        try:
            return bool(
                await self._client.set(f"{self._prefix}lock:{key}", "1", nx=True, ex=ttl_seconds)
            )
        except redis.RedisError:
            logger.warning("Lock failed; allowing %s", key, exc_info=True)
            return True

    async def unlock(self, key: str) -> None:
        try:
            await self._client.delete(f"{self._prefix}lock:{key}")
        except redis.RedisError:
            logger.warning("Unlock failed for %s; it expires on its own", key, exc_info=True)
