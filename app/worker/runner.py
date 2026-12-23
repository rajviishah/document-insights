import asyncio
import contextlib
import random
import socket
import uuid
from datetime import UTC, datetime, timedelta

import structlog
from pymongo.errors import PyMongoError

from app.config import Settings
from app.models.document import DocumentRecord, ResultSource
from app.repositories.documents import DocumentRepository
from app.services.cache import SummaryCache
from app.services.locks import ContentLock, LockResult
from app.services.rate_limiter import ActiveJobLimiter
from app.services.summarizer import MockSummarizer, SummarizationError

log = structlog.get_logger(__name__)


def retry_delay(attempt: int, *, base: float, cap: float, rng: random.Random | None = None) -> float:
    """Exponential backoff with full jitter: uniform(0, min(cap, base * 2^(attempt-1)))."""
    ceiling = min(cap, base * 2 ** max(attempt - 1, 0))
    return (rng or random).uniform(0, ceiling)


class Worker:
    """Pulls queued documents from MongoDB and runs them through the summarizer.

    One asyncio event loop per process, up to `concurrency` jobs in flight at a
    time. The work is I/O bound (waiting on the "model", Mongo and Redis), so
    coroutines give real concurrency without threads. Scale out by running more
    worker processes/containers; the atomic claim in MongoDB keeps them from
    stepping on each other.
    """

    def __init__(
        self,
        settings: Settings,
        repo: DocumentRepository,
        cache: SummaryCache,
        limiter: ActiveJobLimiter,
        lock: ContentLock,
        summarizer: MockSummarizer,
        *,
        worker_id: str | None = None,
    ):
        self.settings = settings
        self.repo = repo
        self.cache = cache
        self.limiter = limiter
        self.lock = lock
        self.summarizer = summarizer
        self.worker_id = worker_id or f"{socket.gethostname()}-{uuid.uuid4().hex[:6]}"
        self._stopping = asyncio.Event()
        self._in_flight: set[asyncio.Task] = set()

    def stop(self) -> None:
        self._stopping.set()

    async def run(self) -> None:
        log.info("worker.started", worker_id=self.worker_id, concurrency=self.settings.worker_concurrency)
        reaper = asyncio.create_task(self._reap_forever(), name="reaper")
        try:
            await self._claim_loop()
        finally:
            reaper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await reaper
            await self._drain()
            log.info("worker.stopped", worker_id=self.worker_id)

    async def _claim_loop(self) -> None:
        slots = asyncio.Semaphore(self.settings.worker_concurrency)
        while not self._stopping.is_set():
            await slots.acquire()
            if self._stopping.is_set():
                slots.release()
                break

            try:
                record = await self.repo.claim_next(self.worker_id, datetime.now(UTC))
            except PyMongoError as exc:
                slots.release()
                log.error("worker.claim_failed", error=str(exc))
                await self._sleep(self.settings.worker_poll_interval_seconds * 5)
                continue

            if record is None:
                slots.release()
                await self._sleep(self.settings.worker_poll_interval_seconds)
                continue

            task = asyncio.create_task(self.process(record), name=f"job-{record.id}")
            self._in_flight.add(task)
            task.add_done_callback(self._in_flight.discard)
            task.add_done_callback(lambda _: slots.release())

    async def _drain(self) -> None:
        if not self._in_flight:
            return
        grace = self.settings.worker_shutdown_grace_seconds
        log.info("worker.draining", jobs=len(self._in_flight), grace_seconds=grace)
        _, pending = await asyncio.wait(self._in_flight, timeout=grace)
        for task in pending:
            task.cancel()
        if pending:
            # Cancelled jobs put themselves back in the queue (see process()).
            await asyncio.wait(pending)

    async def _sleep(self, seconds: float) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._stopping.wait(), timeout=seconds)

    async def process(self, record: DocumentRecord) -> None:
        bound = log.bind(document_id=str(record.id), user_id=record.user_id, attempt=record.attempts)
        doc_id = str(record.id)
        lock_owner = record.lease_id or doc_id
        lock_state = LockResult.UNAVAILABLE

        try:
            cached = await self.cache.get(record.content_hash)
            if cached is not None:
                await self._complete(record, cached, ResultSource.CACHE, bound)
                return

            lock_state = await self.lock.acquire(record.content_hash, lock_owner)
            if lock_state is LockResult.HELD_BY_OTHER:
                # Same content is being summarized right now; check back shortly and
                # pick the result up from the cache instead of doing the work twice.
                delay = self.settings.worker_duplicate_wait_seconds * random.uniform(1, 1.5)
                await self.repo.requeue(
                    record,
                    next_attempt_at=datetime.now(UTC) + timedelta(seconds=delay),
                    now=datetime.now(UTC),
                    refund_attempt=True,
                )
                bound.info("job.deferred_duplicate", retry_in_s=round(delay, 1))
                return

            bound.info("job.started")
            summary = await self.summarizer.summarize(record.content)
            # Cache first, then release the lock, so a waiting duplicate finds the result.
            await self.cache.set(record.content_hash, summary)
            await self._complete(record, summary, ResultSource.PROCESSED, bound)

        except SummarizationError as exc:
            await self._handle_failure(record, str(exc), bound)
        except asyncio.CancelledError:
            await self._return_to_queue(record, bound)
            raise
        except Exception as exc:
            # Last line of defence for this job: anything unexpected is logged with a
            # traceback and goes through the normal retry/fail path rather than
            # killing the worker or leaving the document stuck in "processing".
            bound.exception("job.unexpected_error")
            await self._handle_failure(record, f"Internal error: {type(exc).__name__}", bound)
        finally:
            if lock_state is LockResult.ACQUIRED:
                await self.lock.release(record.content_hash, lock_owner)

    async def _complete(self, record: DocumentRecord, summary, source: ResultSource, bound) -> None:
        if await self.repo.mark_completed(record, summary, source, datetime.now(UTC)):
            await self.limiter.release(record.user_id, str(record.id))
            bound.info("job.completed", source=source.value)
        else:
            bound.warning("job.lease_lost", stage="complete")

    async def _handle_failure(self, record: DocumentRecord, error: str, bound) -> None:
        now = datetime.now(UTC)
        try:
            if record.attempts < record.max_attempts:
                delay = retry_delay(
                    record.attempts,
                    base=self.settings.worker_retry_base_seconds,
                    cap=self.settings.worker_retry_max_seconds,
                )
                if await self.repo.requeue(
                    record, next_attempt_at=now + timedelta(seconds=delay), now=now, error=error
                ):
                    bound.warning("job.retry_scheduled", error=error, retry_in_s=round(delay, 1))
                else:
                    bound.warning("job.lease_lost", stage="retry")
                return

            if await self.repo.mark_failed(record, error, now):
                await self.limiter.release(record.user_id, str(record.id))
                bound.error("job.failed", error=error, attempts=record.attempts)
            else:
                bound.warning("job.lease_lost", stage="fail")
        except PyMongoError:
            # Couldn't record the outcome. The job stays "processing" and the reaper
            # will requeue it once the lease goes stale.
            bound.exception("job.failure_not_recorded", error=error)

    async def _return_to_queue(self, record: DocumentRecord, bound) -> None:
        now = datetime.now(UTC)
        try:
            await self.repo.requeue(record, next_attempt_at=now, now=now, refund_attempt=True)
            bound.info("job.returned_to_queue", reason="shutdown")
        except PyMongoError:
            bound.exception("job.return_to_queue_failed")

    # --- recovery -----------------------------------------------------------

    async def _reap_forever(self) -> None:
        while True:
            try:
                await self.reap_stale()
            except PyMongoError:
                log.exception("reaper.failed")
            await asyncio.sleep(self.settings.worker_reaper_interval_seconds)

    async def reap_stale(self) -> int:
        """Recover jobs whose worker died mid-processing (lease older than the stale timeout)."""
        now = datetime.now(UTC)
        cutoff = now - timedelta(seconds=self.settings.worker_stale_after_seconds)
        recovered = 0
        for record in await self.repo.find_stale(cutoff):
            bound = log.bind(document_id=str(record.id), locked_by=record.locked_by, reaper=self.worker_id)
            await self._handle_failure(record, "Worker stopped responding while processing", bound)
            recovered += 1
        if recovered:
            log.info("reaper.recovered", count=recovered)
        return recovered
