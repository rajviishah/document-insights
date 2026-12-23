"""Rate limiter, summary cache and content lock against fakeredis, including Redis outages."""

from datetime import datetime

import fakeredis
import pytest

from app.errors import RateLimitExceeded
from app.models.document import Summary
from app.services.cache import SummaryCache
from app.services.locks import ContentLock, LockResult
from app.services.rate_limiter import ActiveJobLimiter
from app.services.summarizer import build_summary


class FakeRepo:
    """Just the repository methods the Redis-backed services fall back to."""

    def __init__(self):
        self.active: dict[str, list[str]] = {}
        self.summaries: dict[str, Summary] = {}
        self.calls: list[str] = []

    async def active_ids(self, user_id: str) -> list[str]:
        self.calls.append("active_ids")
        return list(self.active.get(user_id, []))

    async def count_active(self, user_id: str) -> int:
        self.calls.append("count_active")
        return len(self.active.get(user_id, []))

    async def latest_summary_for_hash(self, content_hash: str, since: datetime) -> Summary | None:
        self.calls.append("latest_summary_for_hash")
        return self.summaries.get(content_hash)


@pytest.fixture
def server():
    return fakeredis.FakeServer()


@pytest.fixture
def redis(server):
    return fakeredis.FakeAsyncRedis(server=server, decode_responses=True)


@pytest.fixture
def repo():
    return FakeRepo()


@pytest.fixture
def limiter(redis, repo):
    return ActiveJobLimiter(redis, repo, limit=3, key_ttl_seconds=60)


# --- rate limiter -------------------------------------------------------------


async def test_allows_up_to_limit_then_rejects(limiter, repo):
    for i in range(3):
        await limiter.acquire("alice", f"doc{i}")
        repo.active.setdefault("alice", []).append(f"doc{i}")

    with pytest.raises(RateLimitExceeded):
        await limiter.acquire("alice", "doc3")


async def test_limit_is_per_user(limiter):
    for i in range(3):
        await limiter.acquire("alice", f"a{i}")
    await limiter.acquire("bob", "b0")


async def test_release_frees_a_slot_and_is_idempotent(limiter, repo, redis):
    for i in range(3):
        await limiter.acquire("alice", f"doc{i}")
    repo.active["alice"] = ["doc0", "doc1", "doc2"]

    await limiter.release("alice", "doc0")
    await limiter.release("alice", "doc0")  # duplicate release must not free a second slot
    repo.active["alice"] = ["doc1", "doc2"]

    await limiter.acquire("alice", "doc3")
    repo.active["alice"].append("doc3")
    with pytest.raises(RateLimitExceeded):
        await limiter.acquire("alice", "doc4")
    assert await redis.scard("ratelimit:active:alice") == 3


async def test_key_has_ttl(limiter, redis):
    await limiter.acquire("alice", "doc0")
    assert 0 < await redis.ttl("ratelimit:active:alice") <= 60


async def test_stale_redis_entries_are_resynced_from_mongo(limiter, repo, redis):
    # Redis thinks three jobs are active (e.g. a worker crashed before releasing),
    # but MongoDB only has one still queued.
    await redis.sadd("ratelimit:active:alice", "old1", "old2", "live")
    repo.active["alice"] = ["live"]

    await limiter.acquire("alice", "new")

    assert await redis.smembers("ratelimit:active:alice") == {"live", "new"}
    assert 0 < await redis.ttl("ratelimit:active:alice") <= 60  # the rebuild keeps a TTL


async def test_resync_keeps_slots_taken_but_not_yet_in_mongo(limiter, repo, redis):
    # "old" is stale (its worker crashed). B has taken a slot but its Mongo insert
    # hasn't landed yet, so a resync must not drop B or the user ends up over the limit.
    await redis.sadd("ratelimit:active:alice", "old", "live")
    repo.active["alice"] = ["live"]
    await limiter.acquire("alice", "B")  # set is now full: old, live, B

    await limiter.acquire("alice", "A")  # full in Redis -> resync; Mongo doesn't know B yet

    assert await redis.smembers("ratelimit:active:alice") == {"live", "B", "A"}
    repo.active["alice"] = ["live", "B", "A"]
    with pytest.raises(RateLimitExceeded):
        await limiter.acquire("alice", "C")


async def test_released_jobs_are_not_resurrected_by_resync(limiter, repo, redis):
    for i in range(3):
        await limiter.acquire("alice", f"doc{i}")
    await limiter.release("alice", "doc0")  # finished quickly, well inside the reservation window
    await redis.sadd("ratelimit:active:alice", "stale")
    repo.active["alice"] = ["doc1", "doc2"]

    await limiter.acquire("alice", "doc3")

    assert await redis.smembers("ratelimit:active:alice") == {"doc1", "doc2", "doc3"}


async def test_expired_reservation_is_dropped_on_resync(redis, repo):
    # A slot taken by a request that died before inserting into Mongo is freed once
    # its reservation expires.
    limiter = ActiveJobLimiter(redis, repo, limit=3, key_ttl_seconds=60, reservation_ttl_seconds=0)
    for i in range(3):
        await limiter.acquire("alice", f"doc{i}")
    repo.active["alice"] = ["doc0", "doc1"]  # doc2's request crashed before its insert

    await limiter.acquire("alice", "doc3")

    assert await redis.smembers("ratelimit:active:alice") == {"doc0", "doc1", "doc3"}


async def test_falls_back_to_mongo_when_redis_is_down(limiter, repo, server):
    server.connected = False
    repo.active["alice"] = ["a", "b"]
    await limiter.acquire("alice", "c")
    assert "count_active" in repo.calls

    repo.active["alice"] = ["a", "b", "c"]
    with pytest.raises(RateLimitExceeded):
        await limiter.acquire("alice", "d")


async def test_release_when_redis_is_down_does_not_raise(limiter, server):
    server.connected = False
    await limiter.release("alice", "doc0")


# --- summary cache ------------------------------------------------------------


async def test_cache_round_trip_with_ttl(redis, repo):
    cache = SummaryCache(redis, repo, ttl_seconds=100)
    summary = build_summary("Hello there. General Kenobi.")

    assert await cache.get("abc") is None
    await cache.set("abc", summary)

    assert await cache.get("abc") == summary
    assert 0 < await redis.ttl("cache:summary:abc") <= 100
    assert repo.calls == []


async def test_cache_falls_back_to_mongo_when_redis_is_down(redis, repo, server):
    cache = SummaryCache(redis, repo, ttl_seconds=100)
    summary = build_summary("Stored in Mongo.")
    repo.summaries["abc"] = summary

    server.connected = False
    assert await cache.get("abc") == summary
    await cache.set("abc", summary)  # logged, not raised


async def test_corrupt_cache_entry_is_a_miss(redis, repo):
    await redis.set("cache:summary:abc", '{"not": "a summary"}')
    assert await SummaryCache(redis, repo, ttl_seconds=100).get("abc") is None


# --- content lock -------------------------------------------------------------


async def test_content_lock(redis):
    lock = ContentLock(redis, ttl_seconds=30)
    assert await lock.acquire("hash", "owner-a") is LockResult.ACQUIRED
    assert await lock.acquire("hash", "owner-b") is LockResult.HELD_BY_OTHER

    await lock.release("hash", "owner-b")  # not the owner: no effect
    assert await lock.acquire("hash", "owner-b") is LockResult.HELD_BY_OTHER

    await lock.release("hash", "owner-a")
    assert await lock.acquire("hash", "owner-b") is LockResult.ACQUIRED


async def test_content_lock_when_redis_is_down(redis, server):
    server.connected = False
    lock = ContentLock(redis, ttl_seconds=30)
    assert await lock.acquire("hash", "owner") is LockResult.UNAVAILABLE
    await lock.release("hash", "owner")
