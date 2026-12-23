import asyncio
from datetime import UTC, datetime, timedelta

from app.models.document import DocumentStatus
from app.services.summarizer import MockSummarizer, SummarizationError, build_summary
from tests.integration.conftest import upload
from tests.integration.test_api import run_pending


class CountingSummarizer:
    def __init__(self, delay: float = 0.0, fail_times: int = 0):
        self.delay = delay
        self.fail_times = fail_times
        self.calls = 0

    async def summarize(self, text: str):
        self.calls += 1
        await asyncio.sleep(self.delay)
        if self.calls <= self.fail_times:
            raise SummarizationError("boom")
        return build_summary(text)


async def wait_for(predicate, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not await predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.05)


async def test_concurrent_claims_hand_out_each_job_once(client, repo, sample_text):
    for i in range(3):
        await upload(client, f"user{i}", f"{sample_text} {i}")

    now = datetime.now(UTC)
    results = await asyncio.gather(*(repo.claim_next(f"w{i}", now) for i in range(20)))
    claimed = [r for r in results if r is not None]

    assert len(claimed) == 3
    assert len({r.id for r in claimed}) == 3
    assert len({r.lease_id for r in claimed}) == 3


async def test_multiple_workers_never_process_a_job_twice(client, make_worker, repo):
    summarizer = CountingSummarizer(delay=0.05)
    for user in range(4):
        for i in range(3):
            await upload(client, f"user{user}", f"user {user} document {i}")

    workers = [make_worker(summarizer, worker_concurrency=3) for _ in range(3)]
    tasks = [asyncio.create_task(w.run()) for w in workers]

    async def all_done():
        return await repo.collection.count_documents({"status": "completed"}) == 12

    try:
        await wait_for(all_done)
    finally:
        for w in workers:
            w.stop()
        await asyncio.gather(*tasks)

    assert summarizer.calls == 12
    async for doc in repo.collection.find():
        assert doc["attempts"] == 1


async def test_failed_job_is_retried_then_succeeds(client, make_worker, repo):
    resp = await upload(client, "alice", "Flaky document.")
    summarizer = CountingSummarizer(fail_times=1)
    worker = make_worker(summarizer, worker_max_attempts=3)

    await run_pending(worker)

    doc = await repo.collection.find_one()
    assert doc["status"] == "completed"
    assert doc["attempts"] == 2
    assert summarizer.calls == 2
    assert resp.status_code == 201


async def test_retry_waits_for_backoff(client, make_worker, repo):
    await upload(client, "alice", "Flaky document.")
    worker = make_worker(CountingSummarizer(fail_times=1), worker_retry_base_seconds=60)

    await run_pending(worker)

    doc = await repo.collection.find_one()
    assert doc["status"] == "queued"
    assert doc["error"] == "boom"
    assert doc["next_attempt_at"] > datetime.now(UTC)


async def test_job_fails_after_max_attempts_and_frees_slot(client, app, make_worker, redis):
    # max_attempts is fixed on the document at submit time, so it comes from the API's settings.
    app.state.settings = app.state.settings.model_copy(update={"worker_max_attempts": 2})
    resp = await upload(client, "alice", "Always fails.")
    doc_id = resp.json()["document_id"]
    worker = make_worker(MockSummarizer(min_delay=0, max_delay=0, failure_rate=1))

    await run_pending(worker)

    body = (await client.get(f"/documents/{doc_id}")).json()
    assert body["status"] == "failed"
    assert body["error"] == "Simulated model failure"
    assert body["attempts"] == 2
    assert body["summary"] is None
    assert not await redis.sismember("ratelimit:active:alice", doc_id)


async def test_concurrent_duplicates_are_summarized_once(client, make_worker, repo, sample_text):
    for user in ("alice", "bob", "carol"):
        assert (await upload(client, user, sample_text)).status_code == 201

    summarizer = CountingSummarizer(delay=0.3)
    worker = make_worker(summarizer, worker_concurrency=3)
    task = asyncio.create_task(worker.run())

    async def all_done():
        return await repo.collection.count_documents({"status": "completed"}) == 3

    try:
        await wait_for(all_done)
    finally:
        worker.stop()
        await task

    assert summarizer.calls == 1
    sources = sorted([d["source"] async for d in repo.collection.find()])
    assert sources == ["cache", "cache", "processed"]
    # Waiting on a duplicate is not counted as an attempt.
    async for doc in repo.collection.find():
        assert doc["attempts"] == 1


async def test_reaper_recovers_jobs_from_dead_workers(client, make_worker, repo, redis):
    resp = await upload(client, "alice", "Orphaned document.")
    doc_id = resp.json()["document_id"]

    # A worker claims the job and then "dies".
    long_ago = datetime.now(UTC) - timedelta(minutes=10)
    claimed = await repo.claim_next("dead-worker", datetime.now(UTC))
    await repo.collection.update_one({"_id": claimed.id}, {"$set": {"locked_at": long_ago}})

    worker = make_worker()
    assert await worker.reap_stale() == 1
    doc = await repo.collection.find_one({"_id": claimed.id})
    assert doc["status"] == DocumentStatus.QUEUED
    assert "Worker stopped responding" in doc["error"]

    await run_pending(worker)
    assert (await client.get(f"/documents/{doc_id}")).json()["status"] == "completed"

    # The dead worker waking up late can't overwrite the result: its lease is gone.
    assert not await repo.mark_failed(claimed, "late write", datetime.now(UTC))
    assert (await client.get(f"/documents/{doc_id}")).json()["status"] == "completed"
    assert not await redis.sismember("ratelimit:active:alice", doc_id)


async def test_shutdown_returns_unfinished_jobs_to_queue(client, make_worker, repo):
    await upload(client, "alice", "Slow document.")
    worker = make_worker(CountingSummarizer(delay=10), worker_shutdown_grace_seconds=0.1)
    task = asyncio.create_task(worker.run())

    async def processing():
        return await repo.collection.count_documents({"status": "processing"}) == 1

    await wait_for(processing)
    worker.stop()
    await task

    doc = await repo.collection.find_one()
    assert doc["status"] == "queued"
    assert doc["attempts"] == 0
