import uuid
from datetime import datetime

from bson import ObjectId
from pymongo import ASCENDING, DESCENDING, ReturnDocument
from pymongo.asynchronous.collection import AsyncCollection

from app.models.document import (
    ACTIVE_STATUSES,
    DocumentRecord,
    DocumentStatus,
    ResultSource,
    Summary,
)


def parse_object_id(value: str) -> ObjectId | None:
    return ObjectId(value) if ObjectId.is_valid(value) else None


class DocumentRepository:
    """All MongoDB access for the documents collection.

    State transitions made by the worker are guarded by `lease_id`: every claim
    issues a fresh lease, and complete/fail/requeue only match while the lease is
    still the current one. If the reaper hands a slow job to another worker, the
    original worker's late write simply matches nothing.
    """

    def __init__(self, collection: AsyncCollection):
        self.collection = collection

    async def insert(self, record: DocumentRecord) -> None:
        await self.collection.insert_one(record.to_mongo())

    async def get(self, document_id: ObjectId) -> DocumentRecord | None:
        doc = await self.collection.find_one({"_id": document_id})
        return DocumentRecord.model_validate(doc) if doc else None

    async def list_for_user(
        self,
        user_id: str,
        *,
        status: DocumentStatus | None,
        skip: int,
        limit: int,
    ) -> tuple[list[DocumentRecord], int]:
        query: dict = {"user_id": user_id}
        if status is not None:
            query["status"] = status.value
        total = await self.collection.count_documents(query)
        cursor = (
            self.collection.find(query, projection={"content": 0})
            .sort([("created_at", DESCENDING), ("_id", DESCENDING)])
            .skip(skip)
            .limit(limit)
        )
        # Content can be ~100k chars per document; the list view never shows it.
        items = [DocumentRecord.model_validate({**doc, "content": ""}) async for doc in cursor]
        return items, total

    async def active_ids(self, user_id: str) -> list[str]:
        cursor = self.collection.find(
            {"user_id": user_id, "status": {"$in": [s.value for s in ACTIVE_STATUSES]}},
            projection={"_id": 1},
        )
        return [str(doc["_id"]) async for doc in cursor]

    async def count_active(self, user_id: str) -> int:
        return await self.collection.count_documents(
            {"user_id": user_id, "status": {"$in": [s.value for s in ACTIVE_STATUSES]}}
        )

    async def latest_summary_for_hash(self, content_hash: str, since: datetime) -> Summary | None:
        doc = await self.collection.find_one(
            {
                "content_hash": content_hash,
                "status": DocumentStatus.COMPLETED.value,
                "completed_at": {"$gte": since},
            },
            projection={"summary": 1},
            sort=[("completed_at", DESCENDING)],
        )
        return Summary.model_validate(doc["summary"]) if doc and doc.get("summary") else None

    # --- worker transitions -------------------------------------------------

    async def claim_next(self, worker_id: str, now: datetime) -> DocumentRecord | None:
        # find_one_and_update is atomic on a single document, so two workers
        # racing for the same job cannot both flip it from queued to processing.
        doc = await self.collection.find_one_and_update(
            {"status": DocumentStatus.QUEUED.value, "next_attempt_at": {"$lte": now}},
            {
                "$set": {
                    "status": DocumentStatus.PROCESSING.value,
                    "lease_id": uuid.uuid4().hex,
                    "locked_by": worker_id,
                    "locked_at": now,
                    "updated_at": now,
                },
                "$inc": {"attempts": 1},
            },
            sort=[("next_attempt_at", ASCENDING)],
            return_document=ReturnDocument.AFTER,
        )
        return DocumentRecord.model_validate(doc) if doc else None

    async def mark_completed(
        self,
        record: DocumentRecord,
        summary: Summary,
        source: ResultSource,
        now: datetime,
    ) -> bool:
        return await self._transition(
            record,
            {
                "$set": {
                    "status": DocumentStatus.COMPLETED.value,
                    "summary": summary.model_dump(),
                    "source": source.value,
                    "error": None,
                    "completed_at": now,
                    "updated_at": now,
                },
                "$unset": {"lease_id": "", "locked_by": "", "locked_at": "", "next_attempt_at": ""},
            },
        )

    async def mark_failed(self, record: DocumentRecord, error: str, now: datetime) -> bool:
        return await self._transition(
            record,
            {
                "$set": {
                    "status": DocumentStatus.FAILED.value,
                    "error": error,
                    "completed_at": now,
                    "updated_at": now,
                },
                "$unset": {"lease_id": "", "locked_by": "", "locked_at": "", "next_attempt_at": ""},
            },
        )

    async def requeue(
        self,
        record: DocumentRecord,
        *,
        next_attempt_at: datetime,
        now: datetime,
        error: str | None = None,
        refund_attempt: bool = False,
    ) -> bool:
        update: dict = {
            "$set": {
                "status": DocumentStatus.QUEUED.value,
                "next_attempt_at": next_attempt_at,
                "updated_at": now,
            },
            "$unset": {"lease_id": "", "locked_by": "", "locked_at": ""},
        }
        if error is not None:
            update["$set"]["error"] = error
        if refund_attempt:
            update["$inc"] = {"attempts": -1}
        return await self._transition(record, update)

    async def find_stale(self, locked_before: datetime, limit: int = 100) -> list[DocumentRecord]:
        cursor = self.collection.find(
            {"status": DocumentStatus.PROCESSING.value, "locked_at": {"$lt": locked_before}},
        ).limit(limit)
        return [DocumentRecord.model_validate(doc) async for doc in cursor]

    async def _transition(self, record: DocumentRecord, update: dict) -> bool:
        result = await self.collection.update_one(
            {
                "_id": record.id,
                "status": DocumentStatus.PROCESSING.value,
                "lease_id": record.lease_id,
            },
            update,
        )
        return result.modified_count == 1
