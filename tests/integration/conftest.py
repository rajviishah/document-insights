"""Integration tests run against real MongoDB and Redis.

    docker compose up -d mongo redis
    pytest -m integration

They use their own database and Redis DB index, and are skipped if the
services aren't reachable.
"""

import os
from collections.abc import AsyncIterator

import httpx
import pytest
from pymongo import AsyncMongoClient
from pymongo.errors import PyMongoError
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.config import Settings
from app.db.mongo import DOCUMENTS
from app.main import create_app
from app.repositories.documents import DocumentRepository
from app.services.cache import SummaryCache
from app.services.locks import ContentLock
from app.services.rate_limiter import ActiveJobLimiter
from app.services.summarizer import MockSummarizer
from app.worker.runner import Worker

pytestmark = pytest.mark.integration


@pytest.fixture
def settings() -> Settings:
    return Settings(
        _env_file=None,
        mongo_uri=os.getenv("TEST_MONGO_URI", "mongodb://localhost:27017"),
        mongo_db="document_insights_test",
        mongo_timeout_ms=1000,
        redis_url=os.getenv("TEST_REDIS_URL", "redis://localhost:6379/15"),
        log_json=False,
        log_level="WARNING",
        worker_min_delay_seconds=0,
        worker_max_delay_seconds=0,
        worker_failure_rate=0,
        worker_retry_base_seconds=0,
        worker_duplicate_wait_seconds=0,
        worker_poll_interval_seconds=0.05,
    )


@pytest.fixture
async def mongo(settings) -> AsyncIterator[AsyncMongoClient]:
    client = AsyncMongoClient(settings.mongo_uri, tz_aware=True, serverSelectionTimeoutMS=1000)
    try:
        await client.admin.command("ping")
    except PyMongoError:
        await client.close()
        pytest.skip("MongoDB not reachable; run `docker compose up -d mongo redis`")
    await client.drop_database(settings.mongo_db)
    yield client
    await client.drop_database(settings.mongo_db)
    await client.close()


@pytest.fixture
async def redis(settings) -> AsyncIterator[Redis]:
    client = Redis.from_url(settings.redis_url, decode_responses=True)
    try:
        await client.ping()
    except (RedisError, OSError):
        await client.aclose()
        pytest.skip("Redis not reachable; run `docker compose up -d mongo redis`")
    await client.flushdb()
    yield client
    await client.flushdb()
    await client.aclose()


@pytest.fixture
async def app(settings, mongo, redis):
    application = create_app(settings)
    async with application.router.lifespan_context(application):
        yield application


@pytest.fixture
async def client(app) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.fixture
def repo(mongo, settings) -> DocumentRepository:
    return DocumentRepository(mongo[settings.mongo_db][DOCUMENTS])


@pytest.fixture
def make_worker(settings, repo, redis):
    def _make(summarizer=None, **overrides) -> Worker:
        cfg = settings.model_copy(update=overrides)
        return Worker(
            cfg,
            repo,
            cache=SummaryCache(redis, repo, cfg.cache_ttl_seconds),
            limiter=ActiveJobLimiter(
                redis, repo, limit=cfg.max_active_jobs_per_user, key_ttl_seconds=cfg.rate_limit_key_ttl_seconds
            ),
            lock=ContentLock(redis, cfg.processing_lock_ttl_seconds),
            summarizer=summarizer or MockSummarizer(min_delay=0, max_delay=0, failure_rate=cfg.worker_failure_rate),
        )

    return _make


async def upload(client: httpx.AsyncClient, user_id: str, text: str, filename: str = "doc.txt", **form):
    return await client.post(
        "/documents",
        data={"user_id": user_id, **form},
        files={"file": (filename, text.encode() if isinstance(text, str) else text, "application/octet-stream")},
    )
