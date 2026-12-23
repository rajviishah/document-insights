from datetime import UTC, datetime, timedelta

import structlog
from pydantic import ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.models.document import Summary
from app.repositories.documents import DocumentRepository

log = structlog.get_logger(__name__)


class SummaryCache:
    """Content-hash -> summary cache.

    Redis is the cache. If Redis is unreachable we fall back to looking up the
    most recent completed document with the same hash in MongoDB (indexed), using
    the same TTL window, so a Redis outage costs latency rather than correctness.
    """

    KEY_PREFIX = "cache:summary:"

    def __init__(self, redis: Redis, repo: DocumentRepository, ttl_seconds: int):
        self.redis = redis
        self.repo = repo
        self.ttl_seconds = ttl_seconds

    def _key(self, content_hash: str) -> str:
        return f"{self.KEY_PREFIX}{content_hash}"

    async def get(self, content_hash: str) -> Summary | None:
        try:
            raw = await self.redis.get(self._key(content_hash))
        except RedisError as exc:
            log.warning("cache.redis_unavailable", op="get", error=str(exc), fallback="mongo")
            since = datetime.now(UTC) - timedelta(seconds=self.ttl_seconds)
            return await self.repo.latest_summary_for_hash(content_hash, since)

        if raw is None:
            return None
        try:
            return Summary.model_validate_json(raw)
        except ValidationError:
            # Schema changed since this entry was written; treat as a miss and let it be rewritten.
            log.warning("cache.invalid_entry", content_hash=content_hash)
            return None

    async def set(self, content_hash: str, summary: Summary) -> None:
        try:
            await self.redis.set(self._key(content_hash), summary.model_dump_json(), ex=self.ttl_seconds)
        except RedisError as exc:
            # Not fatal: the result is already persisted on the document in MongoDB.
            log.warning("cache.redis_unavailable", op="set", error=str(exc))
