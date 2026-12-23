import random

import pytest

from app.services.summarizer import MockSummarizer, SummarizationError, build_summary
from app.worker.runner import retry_delay


def test_build_summary_is_deterministic(sample_text):
    first = build_summary(sample_text)
    assert first == build_summary(sample_text)
    assert first.text == "Redis is an in-memory data store. It is often used as a cache."
    assert first.sentence_count == 5
    assert first.word_count == len(sample_text.split())
    assert len(first.key_points) == 3
    assert "the" not in first.keywords


def test_long_lead_is_truncated():
    text = ("word " * 300).strip() + "."
    assert len(build_summary(text).text) <= 400


async def test_summarizer_success(sample_text):
    summarizer = MockSummarizer(min_delay=0, max_delay=0, failure_rate=0)
    summary = await summarizer.summarize(sample_text)
    assert summary == build_summary(sample_text)


async def test_summarizer_failure(sample_text):
    summarizer = MockSummarizer(min_delay=0, max_delay=0, failure_rate=1)
    with pytest.raises(SummarizationError):
        await summarizer.summarize(sample_text)


async def test_failure_rate_is_roughly_honoured(monkeypatch):
    async def no_sleep(_):
        return None

    monkeypatch.setattr("app.services.summarizer.asyncio.sleep", no_sleep)
    summarizer = MockSummarizer(min_delay=10, max_delay=30, failure_rate=0.1, rng=random.Random(42))
    failures = 0
    for _ in range(2000):
        try:
            await summarizer.summarize("Some text.")
        except SummarizationError:
            failures += 1
    assert 140 < failures < 260


def test_retry_delay_grows_and_is_capped():
    rng = random.Random(0)
    for attempt in range(1, 10):
        ceiling = min(60, 5 * 2 ** (attempt - 1))
        assert 0 <= retry_delay(attempt, base=5, cap=60, rng=rng) <= ceiling
    assert retry_delay(1, base=0, cap=60) == 0
