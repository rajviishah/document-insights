import structlog
from pymongo import ASCENDING, DESCENDING, AsyncMongoClient, IndexModel
from pymongo.asynchronous.database import AsyncDatabase

from app.config import Settings

DOCUMENTS = "documents"

log = structlog.get_logger(__name__)


def create_mongo_client(settings: Settings) -> AsyncMongoClient:
    return AsyncMongoClient(
        settings.mongo_uri,
        tz_aware=True,
        serverSelectionTimeoutMS=settings.mongo_timeout_ms,
        appname="document-insights",
    )


async def ensure_indexes(db: AsyncDatabase) -> None:
    await db[DOCUMENTS].create_indexes(
        [
            # Listing a user's documents (optionally by status, newest first)
            # and counting their active jobs.
            IndexModel(
                [("user_id", ASCENDING), ("status", ASCENDING), ("created_at", DESCENDING)],
                name="user_status_created",
            ),
            # Listing without a status filter sorts by created_at only.
            IndexModel([("user_id", ASCENDING), ("created_at", DESCENDING)], name="user_created"),
            # Worker claim query: status=queued AND next_attempt_at <= now, oldest first.
            IndexModel([("status", ASCENDING), ("next_attempt_at", ASCENDING)], name="status_next_attempt"),
            # Reaper: processing jobs whose lease has gone stale.
            IndexModel(
                [("locked_at", ASCENDING)],
                name="processing_locked_at",
                partialFilterExpression={"status": "processing"},
            ),
            # Cache fallback when Redis is down: latest completed result for a hash.
            IndexModel(
                [("content_hash", ASCENDING), ("status", ASCENDING), ("completed_at", DESCENDING)],
                name="hash_status_completed",
            ),
        ]
    )
    log.info("mongo.indexes_ensured", collection=DOCUMENTS)
