from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pymongo.errors import PyMongoError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api.routes import documents, health, users
from app.config import Settings, get_settings
from app.db.mongo import create_mongo_client, ensure_indexes
from app.db.redis import create_redis_client
from app.errors import AppError, RateLimitExceeded
from app.logging_config import RequestLoggingMiddleware, configure_logging

log = structlog.get_logger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.log_json)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        mongo = create_mongo_client(settings)
        redis = create_redis_client(settings)
        app.state.settings = settings
        app.state.mongo = mongo
        app.state.db = mongo[settings.mongo_db]
        app.state.redis = redis
        # Fail startup if Mongo is unreachable: without it the service can't do anything.
        await ensure_indexes(app.state.db)
        log.info("api.started", env=settings.app_env)
        try:
            yield
        finally:
            await redis.aclose()
            await mongo.close()
            log.info("api.stopped")

    app = FastAPI(
        title="Document Insights API",
        version="0.1.0",
        description="Upload a document, poll for its (mock) AI summary.",
        lifespan=lifespan,
    )
    app.add_middleware(RequestLoggingMiddleware)
    _register_error_handlers(app)

    app.include_router(documents.router)
    app.include_router(users.router)
    app.include_router(health.router)
    return app


def _error(status: int, code: str, message: str, details=None, headers=None) -> JSONResponse:
    body = {"error": {"code": code, "message": message, "details": details}}
    return JSONResponse(status_code=status, content=jsonable_encoder(body), headers=headers)


def _register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def handle_app_error(request: Request, exc: AppError) -> JSONResponse:
        headers = dict(exc.headers or {})
        if isinstance(exc, RateLimitExceeded):
            headers.setdefault("Retry-After", str(int(request.app.state.settings.worker_max_delay_seconds) or 1))
        log.info("request.rejected", code=exc.code, status=exc.status_code, reason=exc.message)
        return _error(exc.status_code, exc.code, exc.message, exc.details, headers or None)

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        return _error(422, "validation_error", "Request validation failed", exc.errors())

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "http_error")
        return _error(exc.status_code, code, str(exc.detail), headers=getattr(exc, "headers", None))

    @app.exception_handler(PyMongoError)
    async def handle_mongo_error(request: Request, exc: PyMongoError) -> JSONResponse:
        log.error("mongo.error", error=str(exc), exc_info=exc)
        return _error(503, "database_unavailable", "Database is temporarily unavailable")

    @app.exception_handler(Exception)
    async def handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
        log.error("unhandled_error", exc_info=exc)
        return _error(500, "internal_error", "Internal server error")


app = create_app()
