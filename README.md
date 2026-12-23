# Document Insights API

Users upload a document (`.txt`, `.md`, `.pdf` or `.docx`, or plain text as JSON), the API extracts the text, and a background worker produces a mock summary. Built with FastAPI, MongoDB and Redis.

## Running it

```bash
docker compose up --build
```

This starts the API on `localhost:8000`, one worker, MongoDB and Redis. Swagger docs are at http://localhost:8000/docs.

```bash
# upload a file, or send JSON as in the brief
curl -F user_id=alice -F file=@samples/meeting-notes.pdf localhost:8000/documents
curl -X POST localhost:8000/documents -H 'Content-Type: application/json' \
     -d '{"user_id": "bob", "title": "Notes", "content": "Some text to summarize."}'

curl localhost:8000/documents/<document_id>                  # poll, done after 10-30s
curl "localhost:8000/users/alice/documents?page=1&page_size=10&status=completed"
curl localhost:8000/health

docker compose up -d --scale worker=3                        # more workers
```

All settings are environment variables and are listed in `.env.example`.

To run the API and worker outside Docker (handy while developing), start only the databases with `docker compose up -d mongo redis`, then run `uvicorn app.main:app --reload` and `python -m app.worker` from a virtualenv with `pip install -e ".[dev]"`.

## API

| Endpoint | Returns |
|---|---|
| `POST /documents` | `201` with `document_id` and `status`. `413` too large, `415` unsupported file, `422` invalid input or no text, `429` too many active jobs |
| `GET /documents/{id}` | `200`, or `404` for an unknown or malformed id |
| `GET /users/{user_id}/documents` | `200`, paginated with `page`, `page_size`, `status` |
| `GET /health` | `200` healthy or degraded (Redis down), `503` if MongoDB is down |

`POST /documents` accepts both the JSON body from the brief (`user_id`, `title`, `content`) and a multipart file upload. The `Content-Type` header decides which one is used.

A document goes `queued -> processing -> completed | failed`. If a submission matches content that has already been summarized, the response is `completed` straight away with the summary in it.

Errors always have the same shape: `{"error": {"code": "...", "message": "...", "details": ...}}`.

## Design decisions

### MongoDB is also the job queue

I thought about a Redis queue (RQ, arq, Celery) but went with the documents collection itself:

- The brief gives Redis two jobs (rate limiting and caching) and asks for the service to keep working when Redis is down. With the queue in Redis, a Redis outage would stop all processing.
- There's no "saved the document but lost the enqueue" problem, because the document is the job.
- Claiming is atomic: `find_one_and_update` flips one `queued` document to `processing`, so two workers can never get the same job. There's a test where 20 workers race for one job.

The cost is that idle workers poll Mongo once a second. The query is indexed, so that's fine at this scale. Change streams would be the next step.

Each claim also writes a new `lease_id`. Every later update (complete, retry, fail) checks it, so if a stuck worker's job is handed to someone else, the stuck worker's late write is ignored.

### Worker concurrency

Each worker is a single asyncio process that runs up to 5 jobs at once (`WORKER_CONCURRENCY`). The work is almost all waiting, so async is enough and there's no need for threads. To scale, run more worker containers; the atomic claim keeps them from clashing. PDF parsing is the only CPU-heavy part, and it runs in the API at upload time in a thread.

On shutdown the worker stops taking jobs and gives running ones up to 35s to finish. Anything left over goes back to the queue without counting as a failed attempt.

If a worker crashes mid-job, a reaper that runs in every worker re-queues jobs that have been `processing` for more than 120s.

### Rate limiting

Each user has a Redis set of their active document ids, not a counter. Counters drift when a release happens twice or never happens. Removing an id from a set is safe to repeat.

- The check-and-add runs as a Lua script, so two requests can't both take the last slot.
- MongoDB is the source of truth. When Redis says a user is at the limit, I double-check in Mongo. If Redis has stale ids (for example from a crashed worker), the set is rebuilt so the user isn't locked out.
- A slot is taken just before the document is written to Mongo. To stop a rebuild in that window from dropping it, new slots are kept for 60s even if Mongo doesn't show them yet.
- If Redis is down, I count active documents in Mongo instead.

The 429 response includes a `Retry-After` header.

### Caching

The cache key is the SHA-256 of the extracted text with whitespace collapsed, so the same notes uploaded as `.txt` and as `.pdf` give a cache hit. Entries expire after 24h.

The cache is shared across users. A summary depends only on the content, and the cache stores only the summary, never who sent it. A cache hit still creates a document for the user who submitted it, and it doesn't use up a rate-limit slot.

If Redis is down, the lookup falls back to the latest completed document with the same hash in Mongo.

### Additional items

- **Retries:** a failed job gets up to 3 attempts in total, with exponential backoff plus jitter between them. With retries on, very few documents end up `failed`. Set `WORKER_MAX_ATTEMPTS=1` to see the raw 10% failure rate.
- **Duplicate submissions:** if the same content is submitted several times at once, the first worker takes a Redis lock on the hash. The others wait a few seconds and then pick up the result from the cache, so it's summarized only once.
- **Also done:** `/health`, integration tests with `httpx.AsyncClient`, and `.env.example`.

### MongoDB schema

There's one `documents` collection. It holds the user, title, content, `content_hash`, status, summary and error, plus the queue fields (`attempts`, `next_attempt_at`, `lease_id`, `locked_at`). Indexes:

- `user_id, status, created_at`: listing with a status filter, and counting active jobs
- `user_id, created_at`: listing without a filter
- `status, next_attempt_at`: the worker's claim query
- `locked_at` (only for `processing` documents): the reaper
- `content_hash, status, completed_at`: the cache fallback

IDs are returned as strings. A malformed id gives a 404, not a 500. The list endpoint doesn't return `content`, because it can be up to 100k characters.

### Code structure

```
app/api/          routes and dependency injection, HTTP only
app/services/     business logic: submit flow, rate limiter, cache, lock, text extraction, summarizer
app/repositories/ all MongoDB queries
app/models/       Pydantic models
app/worker/       claim loop, retries, reaper, shutdown
tests/            unit, integration, e2e, and test PDFs in fixtures/
samples/          example files to upload
```

Logs are structured JSON with a request id on every line. Errors are handled in one place: Mongo errors return 503, and unexpected errors are logged and return 500 without internal details. The worker never swallows exceptions; a failing job goes through the normal retry path.

## Edge cases

- **Redis down:** uploads still work. Rate limiting and the cache fall back to Mongo, and `/health` reports `degraded`. Duplicate detection is off, so duplicates are processed twice.
- **Scanned (image-only), encrypted or corrupt PDFs:** `422`. A file whose content doesn't match its extension (for example a text file renamed to `.pdf`) gets `415`.
- **Non-UTF-8 text file:** `422`.

**Known gap:** when Redis is down, the Mongo fallback for the rate limit isn't atomic. Two requests at exactly the same moment could let a user reach 4 active jobs. I accepted that for the degraded mode.

## Assumptions

- There's no auth: `user_id` is trusted and only checked for format. In production it would come from a token.
- Only the extracted text is stored, not the original file.
- Limits are 5 MB per upload and 100k characters of text. Both are configurable.
- "Identical content" means identical text after extraction, not identical bytes.
- The mock summary is built from the first sentences and the top keywords of the text, so tests can check it.

## Testing

```bash
pip install -e ".[dev]"
pytest tests/unit                  # no services needed
docker compose up -d mongo redis
pytest                             # unit + integration
```

There are 52 unit tests and 23 integration tests. The integration tests run against real MongoDB and Redis, using a separate test database. They cover the status codes, the full job lifecycle, cache hits across formats, rate limiting, workers racing for the same job, retries, crash recovery and shutdown.

There's also an end-to-end check against the running stack. It uses generated test PDFs: valid documents in `tests/fixtures/pdfs/valid/`, and broken or unsupported ones in `invalid/`.

```bash
docker compose up --build -d
python tests/fixtures/make_pdfs.py
python tests/e2e/smoke.py
```

Results print to the terminal. To save them, add `--junitxml=tests/results/pytest.xml` to the pytest command (that folder is git-ignored).

## With more time

- Authentication, and checking that a document belongs to the user asking for it
- Change streams instead of polling
- Metrics and tracing (queue depth, latency, cache hit rate)
- An atomic rate limit when Redis is down
- Storing original files, and OCR for scanned PDFs
- A way to list and re-run failed jobs
- Adding a summarizer version to the cache key
- A CI pipeline running lint and tests

I used an AI assistant along the way for scaffolding, reviewing edge cases and drafting tests. The design decisions are my own, and I've reviewed and tested the code.
