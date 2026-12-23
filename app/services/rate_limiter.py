import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.errors import RateLimitExceeded
from app.repositories.documents import DocumentRepository

log = structlog.get_logger(__name__)

# KEYS[1] = set of the user's active document ids
# KEYS[2] = sorted set of reservations: document id -> expiry (unix seconds)
# ARGV    = limit, key_ttl, document_id, reservation_ttl, resync flag, then (when
#           resyncing) the ids MongoDB currently has as queued/processing.
#
# Everything runs in one script, so the check, the add and the optional resync are
# atomic with respect to every other submit and release for this user.
#
# A reservation covers the gap between taking a slot and the document's MongoDB
# insert landing. Without it, a resync that read MongoDB just before that insert
# would drop the slot, and the user could end up with more active jobs than allowed.
_ACQUIRE = """
local active, reserved = KEYS[1], KEYS[2]
local limit, key_ttl, doc_id = tonumber(ARGV[1]), tonumber(ARGV[2]), ARGV[3]
local reservation_ttl, resync = tonumber(ARGV[4]), ARGV[5] == '1'

if redis.call('SISMEMBER', active, doc_id) == 1 then
    return 1
end

if resync then
    -- Rebuild as: active in MongoDB, plus slots still inside their reservation window.
    local now = tonumber(redis.call('TIME')[1])
    redis.call('ZREMRANGEBYSCORE', reserved, '-inf', now)
    local keep = {}
    for i = 6, #ARGV do
        keep[ARGV[i]] = true
    end
    for _, id in ipairs(redis.call('ZRANGE', reserved, 0, -1)) do
        keep[id] = true
    end
    redis.call('DEL', active)
    for id in pairs(keep) do
        redis.call('SADD', active, id)
    end
    -- DEL dropped the TTL; put it back (a no-op if the set ended up empty).
    redis.call('EXPIRE', active, key_ttl)
end

if redis.call('SCARD', active) >= limit then
    return 0
end

local now = tonumber(redis.call('TIME')[1])
redis.call('SADD', active, doc_id)
redis.call('EXPIRE', active, key_ttl)
redis.call('ZADD', reserved, now + reservation_ttl, doc_id)
redis.call('EXPIRE', reserved, key_ttl)
return 1
"""


class ActiveJobLimiter:
    """Caps how many queued/processing documents a user can have at once.

    Each user gets a Redis set of their active document ids rather than a bare
    counter. Releasing is then idempotent (SREM of an id that is already gone is
    a no-op), so a retried or duplicated release can't push the count below the
    truth, which is the usual way INCR/DECR counters drift.

    MongoDB stays the source of truth:
    - when Redis says the user is at the limit, we re-check against MongoDB and
      rebuild the set if it holds stale ids (e.g. a worker died before releasing).
      Slots taken in the last few seconds are kept even if MongoDB doesn't show
      them yet, since their insert may still be in flight;
    - when Redis is down, we count active documents in MongoDB directly.
    """

    KEY_PREFIX = "ratelimit:active:"
    RESERVATION_PREFIX = "ratelimit:reserved:"

    def __init__(
        self,
        redis: Redis,
        repo: DocumentRepository,
        *,
        limit: int,
        key_ttl_seconds: int,
        reservation_ttl_seconds: int = 60,
    ):
        self.redis = redis
        self.repo = repo
        self.limit = limit
        self.key_ttl_seconds = key_ttl_seconds
        # Far longer than a MongoDB insert takes; short enough that a slot taken by a
        # request that crashed before inserting is freed at the next resync after it.
        self.reservation_ttl_seconds = reservation_ttl_seconds
        self._acquire_script = redis.register_script(_ACQUIRE)

    def _keys(self, user_id: str) -> list[str]:
        return [f"{self.KEY_PREFIX}{user_id}", f"{self.RESERVATION_PREFIX}{user_id}"]

    async def acquire(self, user_id: str, document_id: str) -> None:
        try:
            allowed = await self._try_acquire(user_id, document_id)
            if not allowed:
                allowed = await self._resync_and_retry(user_id, document_id)
        except RedisError as exc:
            log.warning("rate_limiter.redis_unavailable", error=str(exc), fallback="mongo")
            # Without Redis this check isn't atomic: two simultaneous requests can
            # both read limit-1. Acceptable while degraded, see README.
            allowed = await self.repo.count_active(user_id) < self.limit

        if not allowed:
            raise RateLimitExceeded(
                f"User already has {self.limit} documents queued or processing",
                details={"limit": self.limit},
            )

    async def release(self, user_id: str, document_id: str) -> None:
        active, reserved = self._keys(user_id)
        try:
            async with self.redis.pipeline(transaction=True) as pipe:
                pipe.srem(active, document_id)
                # Drop the reservation too, or a resync within its window would re-add the id.
                pipe.zrem(reserved, document_id)
                await pipe.execute()
        except RedisError as exc:
            # The stale id is cleaned up by _resync_and_retry the next time it matters.
            log.warning("rate_limiter.release_failed", user_id=user_id, document_id=document_id, error=str(exc))

    async def _try_acquire(self, user_id: str, document_id: str, mongo_active: list[str] | None = None) -> bool:
        resync = mongo_active is not None
        result = await self._acquire_script(
            keys=self._keys(user_id),
            args=[
                self.limit,
                self.key_ttl_seconds,
                document_id,
                self.reservation_ttl_seconds,
                "1" if resync else "0",
                *(mongo_active or []),
            ],
        )
        return result == 1

    async def _resync_and_retry(self, user_id: str, document_id: str) -> bool:
        active = await self.repo.active_ids(user_id)
        if len(active) >= self.limit:
            return False
        log.info("rate_limiter.resync", user_id=user_id, redis_limit_hit=True, mongo_active=len(active))
        return await self._try_acquire(user_id, document_id, mongo_active=active)
