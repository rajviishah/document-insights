"""Entry point: python -m app.worker"""

import asyncio
import signal

import structlog

from app.config import get_settings
from app.db.mongo import DOCUMENTS, create_mongo_client, ensure_indexes
from app.db.redis import create_redis_client
from app.logging_config import configure_logging
from app.repositories.documents import DocumentRepository
from app.services.cache import SummaryCache
from app.services.locks import ContentLock
from app.services.rate_limiter import ActiveJobLimiter
from app.services.summarizer import MockSummarizer
from app.worker.runner import Worker

log = structlog.get_logger("app.worker")


async def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_json)

    mongo = create_mongo_client(settings)
    redis = create_redis_client(settings)
    try:
        db = mongo[settings.mongo_db]
        await ensure_indexes(db)
        repo = DocumentRepository(db[DOCUMENTS])
        worker = Worker(
            settings,
            repo,
            cache=SummaryCache(redis, repo, settings.cache_ttl_seconds),
            limiter=ActiveJobLimiter(
                redis,
                repo,
                limit=settings.max_active_jobs_per_user,
                key_ttl_seconds=settings.rate_limit_key_ttl_seconds,
            ),
            lock=ContentLock(redis, settings.processing_lock_ttl_seconds),
            summarizer=MockSummarizer(
                min_delay=settings.worker_min_delay_seconds,
                max_delay=settings.worker_max_delay_seconds,
                failure_rate=settings.worker_failure_rate,
            ),
        )

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, worker.stop)

        await worker.run()
    finally:
        await redis.aclose()
        await mongo.close()


if __name__ == "__main__":
    asyncio.run(main())
