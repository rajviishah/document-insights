"""End-to-end smoke test against a running stack.

    docker compose up --build -d
    python tests/fixtures/make_pdfs.py
    python tests/e2e/smoke.py [--base-url http://localhost:8000]

Uploads every file in tests/fixtures/pdfs/, checks the status codes, waits for the
valid ones to finish (10-30s each with the default worker settings), then checks
the cache, the rate limit, listing, 404 and health. Exits non-zero on any failure.
"""

import argparse
import asyncio
import sys
import time
import uuid
from pathlib import Path

import httpx

PDFS = Path(__file__).resolve().parent.parent / "fixtures" / "pdfs"

EXPECTED_REJECTIONS = {
    "invalid/image-only.pdf": 422,
    "invalid/blank-page.pdf": 422,
    "invalid/encrypted.pdf": 422,
    "invalid/corrupt.pdf": 422,
    "invalid/not-a-pdf.pdf": 415,
    "invalid/too-large.pdf": 413,
}
VALID = [
    "valid/quarterly-report.pdf",
    "valid/product-spec.pdf",
    "valid/research-abstract.pdf",
    "valid/multipage-handbook.pdf",
    "valid/unicode-text.pdf",
]
POLL_TIMEOUT_S = 240  # covers 3 attempts of up to 30s plus retry backoff

failures: list[str] = []
run = uuid.uuid4().hex[:6]  # unique user ids per run so old data doesn't interfere


def check(ok: bool, label: str, detail: str = "") -> None:
    print(f"  {'PASS' if ok else 'FAIL'}  {label}{'  -- ' + detail if detail and not ok else ''}")
    if not ok:
        failures.append(label)


async def upload(client: httpx.AsyncClient, user: str, name: str) -> httpx.Response:
    path = PDFS / name
    with path.open("rb") as fh:
        files = {"file": (path.name, fh, "application/pdf")}
        return await client.post("/documents", data={"user_id": user}, files=files)


async def wait_for(client: httpx.AsyncClient, doc_id: str) -> dict:
    deadline = time.monotonic() + POLL_TIMEOUT_S
    while True:
        doc = (await client.get(f"/documents/{doc_id}")).json()
        if doc["status"] in ("completed", "failed") or time.monotonic() > deadline:
            return doc
        await asyncio.sleep(2)


async def main(base_url: str) -> int:
    missing = [n for n in [*VALID, *EXPECTED_REJECTIONS] if not (PDFS / n).exists()]
    if missing:
        print(f"Missing {missing}; run: python tests/fixtures/make_pdfs.py")
        return 2

    async with httpx.AsyncClient(base_url=base_url, timeout=30) as client:
        print("Health")
        r = await client.get("/health")
        check(r.status_code == 200 and r.json()["status"] == "healthy", "GET /health is healthy", r.text)

        print("Rejections")
        for name, expected in EXPECTED_REJECTIONS.items():
            r = await upload(client, f"reject-{run}", name)
            check(r.status_code == expected, f"{name} -> {expected}", f"got {r.status_code}: {r.text[:200]}")

        print("Not found")
        r = await client.get("/documents/000000000000000000000000")
        check(r.status_code == 404, "unknown id -> 404")
        r = await client.get("/documents/not-an-id")
        check(r.status_code == 404, "malformed id -> 404")

        print("Valid uploads (one user each, so the rate limit doesn't kick in)")
        submitted: dict[str, str] = {}
        for i, name in enumerate(VALID):
            r = await upload(client, f"user{i}-{run}", name)
            ok = r.status_code == 201 and r.headers.get("location", "").startswith("/documents/")
            check(ok, f"{name} -> 201 + Location", f"got {r.status_code}: {r.text[:200]}")
            if ok:
                body = r.json()
                # completed straight away means an earlier run already cached this content
                submitted[name] = body["document_id"]
                print(f"        {body['document_id']}  status={body['status']}")

        print(f"Waiting for processing (up to {POLL_TIMEOUT_S}s)...")
        started = time.monotonic()
        results = await asyncio.gather(*(wait_for(client, d) for d in submitted.values()))
        for name, doc in zip(submitted, results, strict=True):
            ok = doc["status"] == "completed" and doc["summary"] and doc["summary"]["word_count"] > 0
            extra = f"attempts={doc.get('attempts')} source={doc.get('source')}"
            check(ok, f"{name} completed ({extra})", f"status={doc['status']} error={doc.get('error')}")
        print(f"        took {time.monotonic() - started:.0f}s")

        print("Cache")
        r = await upload(client, f"cache-{run}", "valid/quarterly-report-relayout.pdf")
        body = r.json()
        check(
            r.status_code == 201 and body["status"] == "completed" and body["summary"] is not None,
            "same text, different layout, different user -> completed immediately from cache",
            r.text[:200],
        )
        if r.status_code == 201:
            doc = (await client.get(f"/documents/{body['document_id']}")).json()
            check(doc.get("source") == "cache", "source == cache", str(doc.get("source")))

        print("Rate limit (3 active jobs per user)")
        user = f"limit-{run}"
        codes = []
        for i in range(4):
            payload = {"user_id": user, "title": f"doc {i}", "content": f"Unique content {uuid.uuid4()} number {i}."}
            r = await client.post("/documents", json=payload)
            codes.append(r.status_code)
        check(codes == [201, 201, 201, 429], "4 JSON submits -> 201, 201, 201, 429", str(codes))
        check("retry-after" in {k.lower() for k in r.headers}, "429 carries Retry-After")

        print("Listing")
        r = await client.get(f"/users/{user}/documents", params={"page": 1, "page_size": 2})
        body = r.json()
        check(r.status_code == 200 and body["total"] == 3 and len(body["items"]) == 2, "page 1 of 2", r.text[:200])
        r = await client.get(f"/users/{user}/documents", params={"status": "completed"})
        check(r.status_code == 200, "status filter accepted")
        r = await client.get(f"/users/{user}/documents", params={"status": "bogus"})
        check(r.status_code == 422, "bad status filter -> 422")

    print()
    if failures:
        print(f"{len(failures)} check(s) failed:")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("All checks passed.")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://localhost:8000")
    sys.exit(asyncio.run(main(parser.parse_args().base_url)))
