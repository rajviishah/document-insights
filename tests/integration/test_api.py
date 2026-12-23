from bson import ObjectId

from tests.conftest import make_docx, make_pdf
from tests.integration.conftest import upload


async def run_pending(worker) -> int:
    """Claim and process queued jobs one at a time until none are due."""
    from datetime import UTC, datetime

    processed = 0
    while record := await worker.repo.claim_next(worker.worker_id, datetime.now(UTC)):
        await worker.process(record)
        processed += 1
    return processed


async def test_upload_txt_returns_201_and_is_queued(client, sample_text):
    resp = await upload(client, "alice", sample_text, filename="notes.txt", title="My notes")

    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "queued"
    assert body["summary"] is None
    assert resp.headers["location"] == f"/documents/{body['document_id']}"
    assert resp.headers["x-request-id"]

    doc = (await client.get(f"/documents/{body['document_id']}")).json()
    assert doc["status"] == "queued"
    assert doc["title"] == "My notes"
    assert doc["filename"] == "notes.txt"
    assert doc["mime_type"] == "text/plain"
    assert "content" not in doc


async def test_title_defaults_to_file_name(client, sample_text):
    resp = await upload(client, "alice", make_pdf(sample_text), filename="Quarterly Report.pdf")
    assert resp.status_code == 201
    doc = (await client.get(resp.headers["location"])).json()
    assert doc["title"] == "Quarterly Report"
    assert doc["mime_type"] == "application/pdf"


async def test_json_body_is_also_accepted(client, sample_text):
    resp = await client.post("/documents", json={"user_id": "alice", "title": "T", "content": sample_text})
    assert resp.status_code == 201
    assert resp.json()["status"] == "queued"


async def test_full_lifecycle(client, make_worker, sample_text):
    resp = await upload(client, "alice", make_docx(sample_text), filename="report.docx")
    doc_id = resp.json()["document_id"]

    assert await run_pending(make_worker()) == 1

    doc = (await client.get(f"/documents/{doc_id}")).json()
    assert doc["status"] == "completed"
    assert doc["source"] == "processed"
    assert doc["summary"]["text"].startswith("Redis is an in-memory data store.")
    assert doc["attempts"] == 1
    assert doc["completed_at"] is not None


async def test_unknown_and_malformed_ids_return_404(client):
    for doc_id in (str(ObjectId()), "not-an-object-id", "123"):
        resp = await client.get(f"/documents/{doc_id}")
        assert resp.status_code == 404
        assert resp.json()["error"]["code"] == "not_found"


async def test_validation_errors(client):
    resp = await upload(client, "bad user", "text")
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "validation_error"

    # multipart without a "file" part
    resp = await client.post("/documents", data={"user_id": "alice"}, files={"other": ("x.txt", b"x")})
    assert resp.status_code == 422
    assert resp.json()["error"]["details"][0]["loc"] == ["body", "file"]

    resp = await upload(client, "alice", "   \n  ")
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "unprocessable_document"

    resp = await client.post("/documents", json={"user_id": "alice", "title": "t", "content": "x", "extra": 1})
    assert resp.status_code == 422


async def test_unsupported_file_and_content_type(client):
    resp = await upload(client, "alice", b"MZ\x90\x00", filename="tool.exe")
    assert resp.status_code == 415
    assert ".pdf" in resp.json()["error"]["details"]["supported"]

    resp = await client.post("/documents", content=b"hello", headers={"content-type": "text/plain"})
    assert resp.status_code == 415


async def test_file_too_large(client, settings, app):
    app.state.settings = settings.model_copy(update={"max_upload_bytes": 100})
    resp = await upload(client, "alice", "x" * 101)
    assert resp.status_code == 413


async def test_fourth_active_document_is_rejected_with_429(client, make_worker):
    for i in range(3):
        resp = await upload(client, "alice", f"Document number {i}.")
        assert resp.status_code == 201

    resp = await upload(client, "alice", "One too many.")
    assert resp.status_code == 429
    assert resp.json()["error"]["code"] == "rate_limited"
    assert int(resp.headers["retry-after"]) > 0

    # Other users are unaffected.
    assert (await upload(client, "bob", "Bob's document.")).status_code == 201

    # Finishing work frees the slots.
    await run_pending(make_worker())
    assert (await upload(client, "alice", "Now there is room.")).status_code == 201


async def test_identical_content_is_served_from_cache(client, make_worker, sample_text):
    first = await upload(client, "alice", sample_text, filename="a.txt")
    await run_pending(make_worker())

    # Same text, different user and file format: no processing, completed immediately.
    second = await upload(client, "bob", make_pdf(sample_text), filename="b.pdf")
    assert second.status_code == 201
    body = second.json()
    assert body["status"] == "completed"
    assert body["summary"] is not None

    first_doc = (await client.get(f"/documents/{first.json()['document_id']}")).json()
    second_doc = (await client.get(f"/documents/{body['document_id']}")).json()
    assert second_doc["source"] == "cache"
    assert second_doc["summary"] == first_doc["summary"]
    assert second_doc["user_id"] == "bob"


async def test_cache_hits_do_not_count_towards_rate_limit(client, make_worker):
    await upload(client, "alice", "Popular text.")
    await run_pending(make_worker())

    for _ in range(5):
        resp = await upload(client, "alice", "Popular text.")
        assert resp.json()["status"] == "completed"


async def test_list_pagination_and_status_filter(client, make_worker):
    ids = []
    for i in range(3):
        ids.append((await upload(client, "alice", f"Document {i}.")).json()["document_id"])
    await run_pending(make_worker())
    for i in range(3, 5):
        ids.append((await upload(client, "alice", f"Document {i}.")).json()["document_id"])
    await upload(client, "bob", "Not Alice's.")

    page1 = (await client.get("/users/alice/documents", params={"page": 1, "page_size": 2})).json()
    assert page1["total"] == 5
    assert page1["total_pages"] == 3
    assert [d["document_id"] for d in page1["items"]] == [ids[4], ids[3]]  # newest first

    page3 = (await client.get("/users/alice/documents", params={"page": 3, "page_size": 2})).json()
    assert [d["document_id"] for d in page3["items"]] == [ids[0]]

    queued = (await client.get("/users/alice/documents", params={"status": "queued"})).json()
    assert {d["document_id"] for d in queued["items"]} == {ids[3], ids[4]}

    completed = (await client.get("/users/alice/documents", params={"status": "completed"})).json()
    assert completed["total"] == 3

    empty = (await client.get("/users/nobody/documents")).json()
    assert empty == {"items": [], "page": 1, "page_size": 20, "total": 0, "total_pages": 0}


async def test_list_rejects_bad_params(client):
    assert (await client.get("/users/alice/documents", params={"page_size": 101})).status_code == 422
    assert (await client.get("/users/alice/documents", params={"page": 0})).status_code == 422
    assert (await client.get("/users/alice/documents", params={"status": "done"})).status_code == 422


async def test_health(client):
    resp = await client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "healthy"
    assert body["checks"]["mongo"]["ok"] and body["checks"]["redis"]["ok"]


async def test_degraded_when_redis_is_down(client, app, settings, sample_text):
    from redis.asyncio import Redis

    healthy_redis = app.state.redis
    app.state.redis = Redis.from_url("redis://localhost:1/0", socket_connect_timeout=0.2, socket_timeout=0.2)
    try:
        health = await client.get("/health")
        assert health.status_code == 200
        assert health.json()["status"] == "degraded"

        # Submissions still work, with the limit enforced from MongoDB.
        for i in range(3):
            assert (await upload(client, "alice", f"Doc {i}.")).status_code == 201
        assert (await upload(client, "alice", "Doc 3.")).status_code == 429
    finally:
        await app.state.redis.aclose()
        app.state.redis = healthy_redis
