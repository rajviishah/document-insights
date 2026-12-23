from typing import Annotated

from fastapi import Depends, Request
from pymongo.asynchronous.database import AsyncDatabase
from redis.asyncio import Redis

from app.config import Settings
from app.db.mongo import DOCUMENTS
from app.repositories.documents import DocumentRepository
from app.services.cache import SummaryCache
from app.services.documents import DocumentService
from app.services.rate_limiter import ActiveJobLimiter


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_db(request: Request) -> AsyncDatabase:
    return request.app.state.db


def get_redis(request: Request) -> Redis:
    return request.app.state.redis


SettingsDep = Annotated[Settings, Depends(get_settings)]
DbDep = Annotated[AsyncDatabase, Depends(get_db)]
RedisDep = Annotated[Redis, Depends(get_redis)]


def get_repository(db: DbDep) -> DocumentRepository:
    return DocumentRepository(db[DOCUMENTS])


RepoDep = Annotated[DocumentRepository, Depends(get_repository)]


def get_document_service(settings: SettingsDep, redis: RedisDep, repo: RepoDep) -> DocumentService:
    return DocumentService(
        repo=repo,
        cache=SummaryCache(redis, repo, settings.cache_ttl_seconds),
        limiter=ActiveJobLimiter(
            redis,
            repo,
            limit=settings.max_active_jobs_per_user,
            key_ttl_seconds=settings.rate_limit_key_ttl_seconds,
        ),
        max_attempts=settings.worker_max_attempts,
    )


DocumentServiceDep = Annotated[DocumentService, Depends(get_document_service)]
