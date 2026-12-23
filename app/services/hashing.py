import hashlib


def content_hash(text: str) -> str:
    # Hash a whitespace-collapsed form so the same text extracted from a .txt and a
    # .pdf (which differ in line breaks and spacing) still lands on the same cache entry.
    canonical = " ".join(text.split())
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
