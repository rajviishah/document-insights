# Document Insights API

A small backend service where users upload a document (`.txt`, `.md`, `.pdf`, `.docx`), the text is extracted, and a background worker produces a (mock) AI summary. Built with FastAPI, MongoDB and Redis.

- [Requirements at a glance](#requirements-at-a-glance)
- [Running it](#running-it)
- [Trying it out](#trying-it-out)
- [API](#api)
- [How it works](#how-it-works)
- [Design decisions](#design-decisions)
- [Failure modes and edge cases](#failure-modes-and-edge-cases)
- [Assumptions](#assumptions)
- [Testing](#testing)
- [What I'd do with more time](#what-id-do-with-more-time)

## Requirements at a glance

Where each part of the brief lives, for a quick review:

| Brief | Where | Notes |
|---|---|---|
| `POST /documents`, `GET /documents/{id}`, `GET /users/{id}/documents` | `app/api/routes/` | JSON body as in the brief, plus file upload |
| Background worker, 10-30s, ~10% failures | `app/worker/runner.py`, `app/services/summarizer.py` | Atomic claim in MongoDB, leases, reaper |
| Max 3 queued/processing per user, `429`, tracked in Redis | `app/services/rate_limiter.py` | Atomic Lua script, MongoDB as the source of truth |
| Content-hash cache in Redis with a TTL | `app/services/cache.py`, `app/services/hashing.py` | 24h TTL, MongoDB fallback |
| Indexes, content hash, ObjectId handling | `app/db/mongo.py`, `app/repositories/documents.py` | 5 indexes, see [MongoDB schema](#mongodb-schema) |
| Graceful degradation without Redis | cache, rate limiter, lock, `/health` | See [Failure modes](#failure-modes-and-edge-cases) |
| Structured logging, error handling, env config | `app/logging_config.py`, `app/main.py`, `app/config.py` | JSON logs with request ids |
| Docker Compose with one command | `docker-compose.yml` | API, worker, MongoDB, Redis |
| Bonus: `/health`, retries with backoff, concurrent duplicates, `httpx.AsyncClient` tests, `.env.example` | all done | |

## Running it

**Prerequisites:** Docker with Compose v2. To run the tests or the API outside Docker, you also need Python 3.11+.

### With Docker (recommended)

```bash
docker compose up --build        # add -d to run in the background
```

That starts the API on `localhost:8000`, one worker, MongoDB and Redis. Interactive docs are at <http://localhost:8000/docs>.

```bash
docker compose up -d --scale worker=3     # more workers
docker compose logs -f worker             # watch jobs being processed
docker compose down                       # stop (add -v to also delete the data volumes)
```

### Without Docker (for development)

MongoDB and Redis still come from Compose; the API and worker run from your virtualenv:

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
docker compose up -d mongo redis

LOG_JSON=false uvicorn app.main:app --reload --port 8000     # terminal 1
LOG_JSON=false python -m app.worker                          # terminal 2
```

Set `WORKER_MIN_DELAY_SECONDS=1 WORKER_MAX_DELAY_SECONDS=2` on the worker if you don't want to wait 10-30s per job.

Configuration is all environment variables, validated at startup. Each one is documented in [`.env.example`](.env.example); copy it to `.env` to override values when running outside Docker.

## Trying it out

`samples/` holds a few files to try. The same meeting notes are there as `.txt`, `.pdf` and `.docx`, which is handy for seeing the cache work across formats. `tests/fixtures/make_pdfs.py` generates a larger set of test PDFs in `tests/fixtures/pdfs/` (see [Test documents](#test-documents)).

**Upload** a file (multipart) or send text as JSON:

```bash
curl -F user_id=alice -F file=@tests/fixtures/pdfs/valid/research-abstract.pdf localhost:8000/documents

curl -X POST localhost:8000/documents -H 'Content-Type: application/json' \
     -d '{"user_id": "bob", "title": "Note", "content": "Short note about release planning."}'
```

```json
{"document_id": "6b2b62db675d85629d2d1402", "status": "queued", "summary": null, "created_at": "2026-12-23T05:57:47.609740Z"}
```

If the same content was summarized before, the response comes back as `completed` with the summary in it right away.

**Poll** until it's `completed` (10-30s):

```bash
curl localhost:8000/documents/6b2b62db675d85629d2d1401
```

```json
{
  "document_id": "6b2b62db675d85629d2d1401",
  "user_id": "alice",
  "title": "research-abstract",
  "status": "completed",
  "source": "processed",
  "summary": {
    "text": "Abstract We study the effect of caching extracted document text on end-to-end latency in an asynchronous summarization pipeline. Across 12 thousand uploads, a content-hash cache served 31 percent of requests without invoking the model, cutting median latency from 19 seconds to 40 milliseconds.",
    "key_points": ["Abstract We study the effect of caching ...", "Across 12 thousand uploads, ...", "We discuss cache key design, ..."],
    "keywords": ["cache", "latency", "across", "model", "abstract"],
    "word_count": 62,
    "sentence_count": 3,
    "reading_time_minutes": 0.3
  },
  "error": null,
  "filename": "research-abstract.pdf",
  "mime_type": "application/pdf",
  "size_bytes": 1901,
  "attempts": 1,
  "created_at": "2026-12-23T05:57:47.340000Z",
  "updated_at": "2026-12-23T05:58:09.112000Z",
  "completed_at": "2026-12-23T05:58:09.112000Z"
}
```

**List** a user's documents, newest first:

```bash
curl "localhost:8000/users/alice/documents?page=1&page_size=10&status=completed"
```

```json
{
  "items": [
    {"document_id": "6b2b62db675d85629d2d1401", "title": "research-abstract", "status": "completed",
     "filename": "research-abstract.pdf", "created_at": "2026-12-23T05:57:47.340000Z", "completed_at": "2026-12-23T05:58:09.112000Z"}
  ],
  "page": 1, "page_size": 10, "total": 1, "total_pages": 1
}
```

**Health:**

```bash
curl localhost:8000/health
# {"status": "healthy", "checks": {"mongo": {"ok": true, "latency_ms": 1.5, "error": null}, "redis": {"ok": true, "latency_ms": 0.5, "error": null}}}
```

To see the rate limit, send four different documents for the same user while the first three are still processing: the fourth gets a `429`.

## API

| Method | Path | Success | Errors |
|---|---|---|---|
| `POST` | `/documents` | `201` + `Location` header | `413` too large, `415` unsupported type, `422` validation / no extractable text, `429` too many active jobs |
| `GET` | `/documents/{document_id}` | `200` | `404` (unknown *or* malformed id) |
| `GET` | `/users/{user_id}/documents?page=&page_size=&status=` | `200` paginated | `422` bad params |
| `GET` | `/health` | `200` healthy / degraded | `503` MongoDB unreachable |

**Submitting.** The main path is `multipart/form-data` with `user_id`, `file` and an optional `title` (it defaults to the file name). The brief describes a JSON body of `{user_id, title, content}`, so `POST /documents` accepts `application/json` too, and the two are told apart by `Content-Type`. Both go through the same service code.

**Validation** beyond types: `user_id` must match `[A-Za-z0-9][A-Za-z0-9_.@-]{0,63}`, `title` is 1-200 characters, content can't be empty after trimming and is capped at 100k characters, uploads are capped at 5 MB, and a file's extension, declared content type and leading bytes have to agree. `page_size` is 1-100 and `status` must be a real status.

**Status lifecycle:** `queued → processing → completed | failed`. On a retry the document goes from `processing` back to `queued`. `attempts` and `error` show what happened. `source` is `processed` or `cache`.

All errors share one shape:

```json
{"error": {"code": "rate_limited", "message": "User already has 3 documents queued or processing", "details": {"limit": 3}}}
```

Every response carries an `X-Request-ID`. If the client sends one, it's passed through. It also appears on every log line for that request.

## How it works

```
              upload                        claim (atomic)
 client ──► API ──────────► MongoDB  ◄──────────────────── worker(s)
             │  extract text   documents         │  mock summarize (10-30s, ~10% fail)
             │  hash content   (source of truth  │
             │                  + job queue)     │
             └──► Redis ◄────────────────────────┘
                  ratelimit:active:{user}   (who has jobs in flight)
                  cache:summary:{hash}      (finished summaries, TTL 24h)
                  lock:content:{hash}       (same content not processed twice)
```

The submit flow:

1. Validate the form or JSON, then read the file (size-capped) and extract its text in a thread (`asyncio.to_thread`) so PDF parsing doesn't block the event loop.
2. Hash the text with SHA-256 over a whitespace-collapsed form.
3. **Cache hit** → store the document as `completed` with `source: "cache"` and return the summary in the 201 response. This doesn't count against the rate limit, since there is nothing to process.
4. **Cache miss** → take a rate-limit slot (or return 429), insert the document as `queued`, and return.

The worker loop:

1. Atomically claim the oldest due job (`queued → processing`), issuing a fresh `lease_id`.
2. Check the cache again; a duplicate may have finished in the meantime.
3. Take the per-content lock. If another job with the same content is running, put this one back in the queue for a few seconds and read the result from the cache afterwards.
4. Run the summarizer. On success: write the cache, mark the document `completed`, free the user's slot. On failure: retry with backoff, or mark it `failed` and free the slot.

## Design decisions

### MongoDB is both the database and the job queue

I considered a Redis-backed queue (arq/RQ/Celery) and decided against it:

- **The brief gives Redis two jobs**, rate limiting and caching, and asks for graceful degradation when Redis is down. If the queue lived in Redis, a Redis outage would stop all processing, and "degraded" would really mean "down".
- **No dual-write problem.** With a separate broker, "insert document" and "enqueue job" are two writes that can disagree (document saved, enqueue lost). Here the document *is* the job.
- **Race-free claiming falls out naturally.** `find_one_and_update({status: "queued", next_attempt_at <= now}, {$set: {status: "processing", lease_id: <new>}})` is atomic on a single document. Twenty concurrent claimers on one job means one winner, and there's a test for exactly that.

The cost is polling: an idle worker queries Mongo once a second, which hits the `status_next_attempt` index and is cheap at this scale. At higher volume I'd look at change streams to wake workers instead of polling.

### Leases instead of trusting the worker

Every claim writes a new random `lease_id`. Every later transition (complete, fail, retry) filters on `{_id, status: "processing", lease_id}`. If a worker hangs, the reaper hands its job to someone else, and the original worker's late write then matches nothing and can't overwrite the newer result. That's covered by `test_reaper_recovers_jobs_from_dead_workers`.

### Concurrency: asyncio in each process, more processes to scale

Each worker process runs one asyncio loop and processes up to `WORKER_CONCURRENCY` (default 5) jobs at a time, bounded by an `asyncio.Semaphore`. The work is almost entirely waiting (the simulated model call, Mongo, Redis), so coroutines give real concurrency without threads or extra processes. The drivers are async too: PyMongo's native async client and `redis.asyncio`.

To scale out, run more workers: `docker compose up --scale worker=N`. The atomic claim is what makes that safe, so nothing coordinates between workers. The one CPU-heavy step, PDF/DOCX parsing, runs in the API at upload time via `asyncio.to_thread`.

On `SIGTERM` the worker stops claiming and gives in-flight jobs `WORKER_SHUTDOWN_GRACE_SECONDS` to finish. Anything still running after that is cancelled and put back in the queue without counting as an attempt. `stop_grace_period` in compose is set above the 30s maximum job time to match.

I used PyMongo's built-in async API rather than Motor, because Motor is deprecated in its favour.

### Rate limiting: a Redis set per user, not a counter

The usual approach is `INCR` on submit and `DECR` on finish. It drifts: a double release (e.g. a retry path and the reaper both releasing) pushes the count below the truth, and a crash before release pushes it above.

I store a **set of active document ids** per user (`ratelimit:active:{user_id}`):

- Acquire is a Lua script (`SCARD < limit → SADD`), so it's atomic. Two simultaneous submits can't both take the last slot.
- Release is `SREM doc_id`, which is idempotent. Releasing twice is harmless.
- MongoDB stays the source of truth. When Redis says "at limit", I check the real count in Mongo. If Redis has stale ids (say, a worker died before releasing), the set is rebuilt from Mongo and the request goes through. So a user can't be locked out for an hour by a crash.
- **The rebuild can't drop a slot that was just taken.** A slot is taken *before* the document is inserted into Mongo, so a rebuild that read Mongo in between wouldn't see it. If the rebuild dropped that slot, the user could end up with 4 active jobs. So every acquire also records a 60s reservation (`ratelimit:reserved:{user_id}`, a sorted set scored by expiry). The rebuild keeps Mongo's active ids *plus* any unexpired reservation, and runs inside the same Lua script as the check-and-add, so it's atomic. Release clears the reservation too, so a job that finishes quickly isn't brought back. If a request dies between taking a slot and inserting, its reservation expires and the next rebuild frees the slot.
- The key has a TTL (1h, refreshed on each submit) as a last-resort cleanup.
- **Redis down:** count `queued`/`processing` documents in Mongo instead. This is served by the `user_status_created` index.

The 429 response includes `Retry-After` (30s, the longest a job takes).

### Content cache

- Key: `cache:summary:{sha256}`, value: summary JSON, TTL 24h (`CACHE_TTL_SECONDS`). Summaries are a pure function of the content, so the only reason to expire them is memory, or picking up a better model later.
- **The cache is global, not per user.** The summary depends only on the content, so a hit for one user is valid for everyone. No one's data leaks: each submission still gets its own document owned by the submitting user, and the cache only stores the summary, never who submitted it.
- The hash is computed on the *extracted, whitespace-collapsed* text. Uploading the same notes as `.txt` and then as `.pdf` is a hit, even though PDF extraction changes line breaks. There's a test for txt/pdf/docx producing the same hash.
- **Redis down:** look up the most recent `completed` document with the same `content_hash` in Mongo, within the same TTL window (indexed: `hash_status_completed`). The cache keeps working, just slower.

### Concurrent duplicate submissions (bonus)

If the same content is submitted several times before the first finishes, the cache can't help yet. The worker takes a short-lived Redis lock, `lock:content:{hash}` (`SET NX EX 120`), before calling the summarizer. A second job with the same hash that finds the lock held is put back in the queue for ~3s. That wait **doesn't count as an attempt**. On its next run it finds the cache filled and completes with `source: "cache"`. The cache is written *before* the lock is released, so there's no gap where neither is set.

I chose this over making later submissions point at the first job. Each document stays independent, so if the first job fails permanently, the duplicates just process normally on their next attempt. If Redis is down, there's no lock and duplicates are processed independently. That wastes some work but is never wrong.

### Retries with backoff (bonus)

A failed job is re-queued with `next_attempt_at = now + uniform(0, min(300, 5 * 2^(attempt-1)))`, which is exponential backoff with full jitter. After `WORKER_MAX_ATTEMPTS` (default 3) it becomes `failed`, and `error` holds the last message. A document stays `queued` during its backoff, so it keeps its rate-limit slot: the user's work is still in flight.

Note that with retries on, the ~10% simulated failure rate rarely results in a final `failed` status (0.1³). Set `WORKER_MAX_ATTEMPTS=1` to see the raw 10% failure rate. Failed attempts are visible in the worker logs (`job.retry_scheduled`) and in each document's `attempts` count.

### MongoDB schema

One `documents` collection. Key fields: `user_id`, `title`, `content`, `content_hash`, `status`, `summary`, `error`, `source` (`processed` | `cache`), file metadata (`filename`, `mime_type`, `size_bytes`), and the queue fields `attempts`, `max_attempts`, `next_attempt_at`, `lease_id`, `locked_by`, `locked_at`. Timestamps are UTC.

| Index | Serves |
|---|---|
| `user_id, status, created_at desc` | list with status filter, active-job count |
| `user_id, created_at desc` | list without a filter (newest first) |
| `status, next_attempt_at` | worker claim query |
| `locked_at` (partial: `status = processing`) | reaper looking for stale jobs |
| `content_hash, status, completed_at desc` | cache fallback when Redis is down |

Indexes are created idempotently at startup by both the API and the worker. ObjectIds are exposed as strings (`document_id`). A malformed id returns 404 instead of 500, since from the client's view it simply doesn't exist. The list endpoint leaves `content` out of its projection, because the text can be up to 100k characters per document.

### Code layout

```
app/
  api/routes/        HTTP only: parse the request, call a service, shape the response
  api/deps.py        dependency injection wiring
  services/          business logic: submit flow, rate limiter, cache, lock, extraction, summarizer
  repositories/      all MongoDB queries live here
  models/            Pydantic models (API schemas + the stored record)
  worker/            claim loop, retries, reaper, graceful shutdown
  config.py          pydantic-settings, all env-driven
  logging_config.py  structlog JSON logs + request-id middleware
tests/
  unit/              no services needed
  integration/       real MongoDB + Redis, httpx.AsyncClient
  e2e/smoke.py       end-to-end checks against a running stack
  fixtures/          make_pdfs.py and the PDFs it generates (pdfs/valid, pdfs/invalid)
  results/           saved test reports (git-ignored)
samples/             small example files in each supported format, for trying the API by hand
```

The routes never touch Mongo or Redis directly. The API and the worker share the service and repository code.

### Production-readiness bits

- **Structured logging:** one JSON object per line (`LOG_JSON=false` gives readable console output). Each request logs one line with method, path, status and duration. Worker events (`job.started`, `job.retry_scheduled`, `job.failed`, ...) carry `document_id`, `user_id` and `attempt`.
- **Errors:** domain errors map to status codes in one exception handler. Mongo errors become `503`, and anything unexpected is logged with a traceback and returns `500` with no internals. There are no silent `except: pass` blocks. The worker's one broad `except Exception` logs the traceback and sends the job through the normal retry/fail path, so a bug can't leave a document stuck in `processing` or kill the worker.
- **Config:** everything comes from the environment and is validated at startup. For example, it refuses to start if the stale-job timeout is shorter than the longest job.
- **Health:** `/health` pings both dependencies with a timeout. `healthy` when both are up, `degraded` (still 200) when Redis is down, `503` when Mongo is down. Compose uses it as the API container's healthcheck.
- **Container:** a slim image running as a non-root user. The dependency layer is cached separately from the code.

## Failure modes and edge cases

| Scenario | What happens |
|---|---|
| Redis down | Submits work: rate limit is counted in Mongo, cache is looked up in Mongo. `/health` reports `degraded`. Duplicate detection is off, so duplicates are processed twice. |
| Redis restarts without data | Cache misses until it refills. Rate-limit sets are rebuilt from Mongo on demand. Compose turns on AOF persistence for Redis anyway. |
| Worker crashes mid-job | The job stays `processing` until its lease is 120s old, then the reaper (run by every worker) re-queues it as a failed attempt. |
| Worker stopped gracefully | In-flight jobs finish within the grace period, or go back to `queued` without using up an attempt. |
| Two workers claim at once | Only one `find_one_and_update` matches. |
| Slow worker finishes after its job was reaped | Its write is ignored (lease mismatch). |
| Same content submitted 3 times at once | Summarized once. The other two wait on the lock and complete from the cache. |
| Mongo insert fails after the rate-limit slot was taken | The slot is released before the error propagates. |
| Stale ids trigger a rebuild while another upload from the same user is mid-insert | The in-flight slot is kept (reservation), so the user can't go over the limit. |
| Image-only (scanned) PDF | No extractable text → `422`. OCR is out of scope. |
| Encrypted / corrupt PDF, renamed binary | `422` / `415`. The file's leading bytes (`%PDF-`, `PK..`) must match its extension. |
| Non-UTF-8 `.txt` | `422`, with a message saying UTF-8 is required. |

**Known gap:** when Redis is down, the Mongo fallback for the rate limit is check-then-insert, not atomic. Two requests arriving at the same instant could let a user reach 4 active jobs. I accepted that for the degraded path. Fixing it properly would need a per-user counter document updated with a conditional `$inc`.

## Assumptions

- **No authentication.** `user_id` is trusted as given and validated only for format (`[A-Za-z0-9][A-Za-z0-9_.@-]{0,63}`). In production it would come from a token, not the request body.
- **The raw file isn't stored**, only the extracted text plus `filename`/`mime_type`/`size_bytes`. Storing originals would mean object storage (S3/GridFS), which seemed beyond the brief.
- Limits: 5 MB upload, 100k characters of extracted text. Both are configurable.
- A cache hit doesn't consume a rate-limit slot. The limit exists to protect processing capacity, and a cache hit uses none.
- "Identical content" means identical *text* after extraction and whitespace normalisation, not identical bytes.
- The "summary" is extractive and deterministic (the first sentences, top keywords, word count, reading time), so tests can assert on it. Its shape is roughly what a real model integration would return.

## Testing

There are three layers: unit tests (no services needed), integration tests (real MongoDB and Redis), and an end-to-end smoke test against the running Compose stack.

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"

pytest tests/unit                 # no external services needed (fakeredis, in-memory fakes)

docker compose up -d mongo redis
pytest                            # unit + integration (integration skips if Mongo/Redis aren't up)
pytest -m integration             # integration only
```

- **Unit (52):** text extraction for every format plus every rejection case, the same text hashing the same across formats, the summarizer (incl. the failure rate within a statistical range), the backoff bounds, the rate limiter (limit, per-user isolation, idempotent release, resync from Mongo without dropping in-flight slots, Redis-down fallback), the cache (TTL, Redis-down fallback, corrupt entries), the content lock, and model validation.
- **Integration (23):** `httpx.AsyncClient` against the real app, with real MongoDB and Redis. Covers status codes (201/404/413/415/422/429), the full upload → process → completed lifecycle, cache hits across users and formats, pagination and the status filter, health (including degraded), 20 concurrent claims producing one winner, 3 workers × 12 jobs processing each job exactly once, retry then success, backoff timing, final failure releasing the slot, concurrent duplicates summarized once, the reaper recovering orphaned jobs and rejecting a late write, and graceful shutdown returning jobs to the queue.

The integration tests use a separate database (`document_insights_test`) and Redis DB 15, and set the simulated delay to zero so they run in a few seconds. They don't touch the data of a running stack.

Lint and format: `ruff check . && ruff format --check .`

### End-to-end smoke test

`tests/e2e/smoke.py` drives the real stack over HTTP with the default worker settings, so it takes about 30s:

```bash
docker compose up --build -d
python tests/fixtures/make_pdfs.py   # writes tests/fixtures/pdfs/{valid,invalid}/
python tests/e2e/smoke.py            # or --base-url http://host:port
```

It uploads every test PDF and checks the response codes, waits for the valid ones to be summarized, re-uploads one document with a different layout under another user and expects a cache hit, sends four documents for one user and expects `201, 201, 201, 429` with `Retry-After`, and checks paging, the status filter, `404`s and `/health`. Each run uses fresh user ids, so earlier data doesn't affect it. It exits non-zero if any check fails.

### Test documents

`tests/fixtures/make_pdfs.py` builds one PDF per behaviour, so every response code on the upload path can be tried by hand. Files under `pdfs/valid/` should be accepted, files under `pdfs/invalid/` rejected:

| File | What it exercises | Expected |
|---|---|---|
| `valid/quarterly-report.pdf`, `valid/product-spec.pdf` (headings, bullets, a table), `valid/research-abstract.pdf`, `valid/unicode-text.pdf` (accented text) | Normal uploads | `201`, then `completed` |
| `valid/multipage-handbook.pdf` | 15 pages, ~23k characters | `201`, then `completed` |
| `valid/quarterly-report-relayout.pdf` | Same words as `quarterly-report.pdf`, different fonts and margins | `201` and `completed` straight away from the cache |
| `invalid/image-only.pdf` | A "scanned" page: text as an image | `422` no extractable text |
| `invalid/blank-page.pdf` | An empty page | `422` |
| `invalid/encrypted.pdf` | Password-protected | `422` |
| `invalid/corrupt.pdf` | `%PDF-` header followed by garbage | `422` |
| `invalid/not-a-pdf.pdf` | A text file renamed to `.pdf` | `415` |
| `invalid/too-large.pdf` | ~9.6 MB, over the 5 MB limit | `413` |

The oversized file isn't committed (see `.gitignore`); the script recreates it.

### Where results go

pytest and the smoke test print to the terminal and don't write reports on their own. `.pytest_cache/` only remembers the last failures so `pytest --lf` can rerun them. To keep a record:

```bash
mkdir -p tests/results
pytest --junitxml=tests/results/pytest.xml | tee tests/results/pytest.txt
python tests/e2e/smoke.py | tee tests/results/smoke.txt
```

`pytest.xml` is JUnit XML, which CI systems and IDEs can display. `tests/results/` is git-ignored. The documents created during a manual or smoke run stay in MongoDB (`document_insights.documents`) and can be browsed through `GET /users/{user_id}/documents`; `docker compose down -v` clears them.

Last full run: 75 passed (52 unit + 23 integration) in about 5s, and all 26 smoke-test checks passed.

## What I'd do with more time

- **Auth:** take `user_id` from a JWT, and check that `GET /documents/{id}` belongs to the caller. Right now anyone with an id can read a document.
- **Wake workers with change streams** instead of polling every second (needs a replica set).
- **Metrics:** queue depth, job latency, cache hit rate, retry/failure counts (Prometheus), plus OpenTelemetry tracing across the API and worker.
- **An atomic rate limit when Redis is down** (see the known gap above).
- **A circuit breaker on Redis**, so that during an outage each request doesn't spend the connect timeout before falling back.
- **Store original files** in object storage, stream uploads to it rather than reading them into memory, and add OCR for scanned PDFs.
- **Dead-letter handling:** a way to list failed documents and re-run them.
- **Cache versioning:** put a summarizer version in the cache key so a model upgrade doesn't serve stale summaries.
- **Mongo replica set and Redis Sentinel** in a production-like compose profile, and a CI pipeline running lint + both test suites.

## Tooling

I used an AI coding assistant during development: for scaffolding, reviewing edge cases, drafting tests and the test scripts, and checking the rate limiter for races (it found the in-flight-slot case described above). The design choices are mine, and I've reviewed and tested all the code.
