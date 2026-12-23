import math
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Generic, TypeVar

from bson import ObjectId
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

USER_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.@-]{0,63}$"

UserId = Annotated[str, StringConstraints(pattern=USER_ID_PATTERN)]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class DocumentStatus(StrEnum):
    QUEUED = "queued"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"


ACTIVE_STATUSES = (DocumentStatus.QUEUED, DocumentStatus.PROCESSING)


class ResultSource(StrEnum):
    PROCESSED = "processed"  # the worker ran the summarizer for this document
    CACHE = "cache"  # summary reused from an earlier document with identical content


class Summary(BaseModel):
    text: str
    key_points: list[str]
    keywords: list[str]
    word_count: int
    sentence_count: int
    reading_time_minutes: float


class DocumentCreate(BaseModel):
    """JSON body for POST /documents when the client sends text instead of a file."""

    model_config = ConfigDict(extra="forbid")

    user_id: UserId
    title: Title
    content: str = Field(min_length=1)

    @field_validator("content")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("content must not be blank")
        return value


class UploadForm(BaseModel):
    """Form fields that accompany a multipart upload."""

    user_id: UserId
    title: Title | None = None


class NewDocument(BaseModel):
    """What the service layer needs to create a document, regardless of how it arrived."""

    user_id: str
    title: str
    content: str
    filename: str | None = None
    mime_type: str | None = None
    size_bytes: int | None = None


class DocumentRecord(BaseModel):
    """A document as stored in MongoDB."""

    model_config = ConfigDict(populate_by_name=True, arbitrary_types_allowed=True)

    id: ObjectId = Field(alias="_id")
    user_id: str
    title: str
    content: str
    content_hash: str
    status: DocumentStatus
    source: ResultSource | None = None
    summary: Summary | None = None
    error: str | None = None

    filename: str | None = None
    mime_type: str | None = None
    size_bytes: int | None = None

    attempts: int = 0
    max_attempts: int = 1
    next_attempt_at: datetime | None = None
    lease_id: str | None = None
    locked_by: str | None = None
    locked_at: datetime | None = None

    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None = None

    def to_mongo(self) -> dict:
        return self.model_dump(by_alias=True, mode="python")


class SubmitResponse(BaseModel):
    document_id: str
    status: DocumentStatus
    summary: Summary | None = None
    created_at: datetime


class DocumentOut(BaseModel):
    document_id: str
    user_id: str
    title: str
    status: DocumentStatus
    source: ResultSource | None
    summary: Summary | None
    error: str | None
    filename: str | None
    mime_type: str | None
    size_bytes: int | None
    attempts: int
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None

    @classmethod
    def from_record(cls, record: DocumentRecord) -> "DocumentOut":
        return cls(document_id=str(record.id), **record.model_dump(exclude={"id"}))


class DocumentListItem(BaseModel):
    document_id: str
    title: str
    status: DocumentStatus
    filename: str | None
    created_at: datetime
    completed_at: datetime | None

    @classmethod
    def from_record(cls, record: DocumentRecord) -> "DocumentListItem":
        return cls(document_id=str(record.id), **record.model_dump(exclude={"id"}))


T = TypeVar("T")


class Page(BaseModel, Generic[T]):
    items: list[T]
    page: int
    page_size: int
    total: int
    total_pages: int

    @classmethod
    def build(cls, items: list[T], page: int, page_size: int, total: int) -> "Page[T]":
        return cls(
            items=items,
            page=page,
            page_size=page_size,
            total=total,
            total_pages=math.ceil(total / page_size) if total else 0,
        )
