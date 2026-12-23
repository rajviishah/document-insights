import asyncio
import time
from typing import Literal

from fastapi import APIRouter, Response
from pydantic import BaseModel
from pymongo.errors import PyMongoError
from redis.exceptions import RedisError

from app.api.deps import DbDep, RedisDep

router = APIRouter(tags=["health"])

CHECK_TIMEOUT_SECONDS = 2.0


class DependencyCheck(BaseModel):
    ok: bool
    latency_ms: float | None = None
    error: str | None = None


class HealthResponse(BaseModel):
    # healthy: everything up. degraded: Redis down, API still serves (slower, see README).
    # unhealthy: MongoDB down, nothing works.
    status: Literal["healthy", "degraded", "unhealthy"]
    checks: dict[str, DependencyCheck]


@router.get(
    "/health",
    response_model=HealthResponse,
    responses={503: {"model": HealthResponse, "description": "MongoDB is unreachable"}},
)
async def health(response: Response, db: DbDep, redis: RedisDep) -> HealthResponse:
    mongo, redis_check = await asyncio.gather(
        _timed(db.command("ping"), PyMongoError),
        _timed(redis.ping(), RedisError),
    )

    if not mongo.ok:
        status = "unhealthy"
        response.status_code = 503
    elif not redis_check.ok:
        status = "degraded"
    else:
        status = "healthy"
    return HealthResponse(status=status, checks={"mongo": mongo, "redis": redis_check})


async def _timed(awaitable, error_type: type[Exception]) -> DependencyCheck:
    started = time.perf_counter()
    try:
        await asyncio.wait_for(awaitable, timeout=CHECK_TIMEOUT_SECONDS)
    except (error_type, TimeoutError, OSError) as exc:
        return DependencyCheck(ok=False, error=f"{type(exc).__name__}: {exc}"[:200])
    return DependencyCheck(ok=True, latency_ms=round((time.perf_counter() - started) * 1000, 1))
