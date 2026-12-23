from enum import Enum

import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError

log = structlog.get_logger(__name__)

# Only delete the lock if we still own it; it may have expired and been taken by someone else.
_RELEASE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""


class LockResult(Enum):
    ACQUIRED = "acquired"
    HELD_BY_OTHER = "held_by_other"
    UNAVAILABLE = "unavailable"


class ContentLock:
    """Per-content-hash lock so identical documents submitted together are summarized once.

    The worker takes this lock before running the summarizer. A second worker
    that picks up a document with the same hash sees the lock held, defers its
    job for a few seconds, and on the next attempt finds the result in the cache.
    """

    KEY_PREFIX = "lock:content:"

    def __init__(self, redis: Redis, ttl_seconds: int):
        self.redis = redis
        self.ttl_seconds = ttl_seconds
        self._release_script = redis.register_script(_RELEASE)

    def _key(self, content_hash: str) -> str:
        return f"{self.KEY_PREFIX}{content_hash}"

    async def acquire(self, content_hash: str, owner: str) -> LockResult:
        try:
            ok = await self.redis.set(self._key(content_hash), owner, nx=True, ex=self.ttl_seconds)
        except RedisError as exc:
            log.warning("content_lock.redis_unavailable", error=str(exc))
            return LockResult.UNAVAILABLE
        return LockResult.ACQUIRED if ok else LockResult.HELD_BY_OTHER

    async def release(self, content_hash: str, owner: str) -> None:
        try:
            await self._release_script(keys=[self._key(content_hash)], args=[owner])
        except RedisError as exc:
            # Lock has a TTL, so worst case it expires on its own.
            log.warning("content_lock.release_failed", error=str(exc))
