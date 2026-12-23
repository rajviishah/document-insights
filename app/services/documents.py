from datetime import UTC, datetime

import structlog
from bson import ObjectId
from pymongo.errors import PyMongoError

from app.errors import NotFoundError
from app.models.document import (
    DocumentRecord,
    DocumentStatus,
    NewDocument,
    ResultSource,
)
from app.repositories.documents import DocumentRepository, parse_object_id
from app.services.cache import SummaryCache
from app.services.hashing import content_hash
from app.services.rate_limiter import ActiveJobLimiter

log = structlog.get_logger(__name__)


class DocumentService:
    def __init__(
        self,
        repo: DocumentRepository,
        cache: SummaryCache,
        limiter: ActiveJobLimiter,
        *,
        max_attempts: int,
    ):
        self.repo = repo
        self.cache = cache
        self.limiter = limiter
        self.max_attempts = max_attempts

    async def submit(self, new: NewDocument) -> DocumentRecord:
        now = datetime.now(UTC)
        doc_id = ObjectId()
        digest = content_hash(new.content)
        base = {
            "_id": doc_id,
            "user_id": new.user_id,
            "title": new.title,
            "content": new.content,
            "content_hash": digest,
            "filename": new.filename,
            "mime_type": new.mime_type,
            "size_bytes": new.size_bytes,
            "max_attempts": self.max_attempts,
            "created_at": now,
            "updated_at": now,
        }

        cached = await self.cache.get(digest)
        if cached is not None:
            # Nothing to process, so this doesn't take one of the user's active slots.
            record = DocumentRecord.model_validate(
                {
                    **base,
                    "status": DocumentStatus.COMPLETED,
                    "source": ResultSource.CACHE,
                    "summary": cached,
                    "completed_at": now,
                }
            )
            await self.repo.insert(record)
            log.info("document.submitted", document_id=str(doc_id), user_id=new.user_id, cache_hit=True)
            return record

        await self.limiter.acquire(new.user_id, str(doc_id))

        record = DocumentRecord.model_validate({**base, "status": DocumentStatus.QUEUED, "next_attempt_at": now})
        try:
            await self.repo.insert(record)
        except PyMongoError:
            await self.limiter.release(new.user_id, str(doc_id))
            raise
        log.info("document.submitted", document_id=str(doc_id), user_id=new.user_id, cache_hit=False)
        return record

    async def get(self, document_id: str) -> DocumentRecord:
        oid = parse_object_id(document_id)
        record = await self.repo.get(oid) if oid else None
        if record is None:
            raise NotFoundError(f"Document {document_id} not found")
        return record

    async def list_for_user(
        self,
        user_id: str,
        *,
        status: DocumentStatus | None,
        page: int,
        page_size: int,
    ) -> tuple[list[DocumentRecord], int]:
        return await self.repo.list_for_user(
            user_id,
            status=status,
            skip=(page - 1) * page_size,
            limit=page_size,
        )
