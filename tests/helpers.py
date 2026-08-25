"""Test object builders. Kept out of conftest so tests can import them by name."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from agent.models import Article, Classification, Cluster, Story  # noqa: E402

NOW = datetime(2026, 8, 25, 9, 0, tzinfo=timezone.utc)


def make_article(title: str, **kw) -> Article:
    """An Article with sane defaults, so a test only states what it is testing."""
    url = kw.pop("url", "https://economictimes.indiatimes.com/" + str(abs(hash(title))))
    defaults = dict(
        url=url,
        canonical_url=kw.pop("canonical_url", url),
        title=title,
        summary=kw.pop("summary", ""),
        publication=kw.pop("publication", "Economic Times"),
        source_id=kw.pop("source_id", "et_banking"),
        tier=kw.pop("tier", 2),
        published_at=kw.pop("published_at", NOW - timedelta(hours=2)),
    )
    return Article(**defaults, **kw)


def make_story(title: str, entity: str, score: float = 1.0, **kw) -> Story:
    article = make_article(title, **kw)
    return Story(
        cluster=Cluster(key=article.id, canonical=article),
        classification=Classification(relevant=True, entity=entity, materiality=4),
        score=score,
    )
