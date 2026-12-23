"""Stand-in for a real summarization model.

It sleeps for a random 10-30s to mimic model latency, fails ~10% of the time,
and otherwise builds a cheap extractive "summary" from the text so the output
is at least deterministic and testable.
"""

import asyncio
import random
import re
from collections import Counter

from app.models.document import Summary

WORDS_PER_MINUTE = 200

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")
_WORD = re.compile(r"[A-Za-z][A-Za-z'-]+")
_STOPWORDS = frozenset(
    """a about above after again against all am an and any are as at be because been before being
    below between both but by can could did do does doing down during each few for from further had
    has have having he her here hers herself him himself his how i if in into is it its itself just
    me more most my myself no nor not now of off on once only or other our ours ourselves out over
    own same she should so some such than that the their theirs them themselves then there these
    they this those through to too under until up very was we were what when where which while who
    whom why will with would you your yours yourself yourselves also may might must shall""".split()
)


class SummarizationError(Exception):
    pass


class MockSummarizer:
    def __init__(
        self,
        *,
        min_delay: float,
        max_delay: float,
        failure_rate: float,
        rng: random.Random | None = None,
    ):
        self.min_delay = min_delay
        self.max_delay = max_delay
        self.failure_rate = failure_rate
        self.rng = rng or random.Random()

    async def summarize(self, text: str) -> Summary:
        await asyncio.sleep(self.rng.uniform(self.min_delay, self.max_delay))
        if self.rng.random() < self.failure_rate:
            raise SummarizationError("Simulated model failure")
        return build_summary(text)


def build_summary(text: str, *, max_points: int = 3, max_keywords: int = 5) -> Summary:
    sentences = [s.strip() for s in _SENTENCE_SPLIT.split(" ".join(text.split())) if s.strip()]
    words = _WORD.findall(text)
    counts = Counter(w.lower() for w in words if w.lower() not in _STOPWORDS and len(w) > 2)

    lead = " ".join(sentences[:2])
    if len(lead) > 400:
        lead = lead[:397].rsplit(" ", 1)[0] + "..."

    return Summary(
        text=lead,
        key_points=[_truncate(s, 200) for s in sentences[:max_points]],
        keywords=[word for word, _ in counts.most_common(max_keywords)],
        word_count=len(text.split()),
        sentence_count=len(sentences),
        reading_time_minutes=round(len(text.split()) / WORDS_PER_MINUTE, 1),
    )


def _truncate(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[: limit - 3].rsplit(" ", 1)[0] + "..."
