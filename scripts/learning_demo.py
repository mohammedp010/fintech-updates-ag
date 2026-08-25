#!/usr/bin/env python3
"""Reproducible proof that the feedback loop changes the digest.

"Gets smarter over time" is easy to claim and hard to believe, so this runs the claim
end to end and prints the diff. It uses the *real* `learn` node and the *real* `rank`
node -- the only thing faked is the inbox, injected through `learn(fetch=...)`, because
the alternative is asking a reviewer to send four emails and wait a day.

It writes to its own throwaway database, so running it never touches learned state:

    make learning-demo
"""
from __future__ import annotations

import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent.models import Article, Category, Classification, Cluster, Story  # noqa: E402
from agent.nodes.learn import learn  # noqa: E402
from agent.nodes.rank import rank  # noqa: E402
from agent.state import DigestState  # noqa: E402
from agent.store.db import Store  # noqa: E402

NOW = datetime(2026, 8, 25, 9, 0, tzinfo=timezone.utc)
DIGEST_ID = "digest-demo"

# Four stories from yesterday's digest, two publications, two categories. Deliberately
# close in score: a loop that only reorders stories already miles apart proves nothing.
FIXTURES = [
    ("s1", "SBI eyes $10 bn from NRIs as RBI swap window nears end",
     "Business Standard", "State Bank of India", Category.REGULATORY, 4),
    ("s2", "RBI net buys $561 million in June amid foreign inflows",
     "Business Standard", "Reserve Bank of India", Category.REGULATORY, 4),
    ("s3", "Federal Bank clarifies on Jana SFB stake acquisition report",
     "Fortune India", "Federal Bank", Category.MA, 4),
    ("s4", "Kotak Mahindra Bank names new head of consumer banking",
     "Fortune India", "Kotak Mahindra Bank", Category.LEADERSHIP, 3),
]


def _stories() -> list[Story]:
    out = []
    for i, (sid, title, pub, entity, category, materiality) in enumerate(FIXTURES):
        article = Article(
            url=f"https://example.com/{sid}", canonical_url=f"https://example.com/{sid}",
            title=title, publication=pub, source_id="demo", tier=2,
            # Staggered so freshness is a real term in the score, not a constant.
            published_at=NOW - timedelta(hours=2 + i),
        )
        out.append(Story(
            cluster=Cluster(key=sid, canonical=article),
            classification=Classification(
                relevant=True, entity=entity, category=category, materiality=materiality
            ),
        ))
    return out


def _ranked(store: Store) -> list[Story]:
    """One ranking pass, reading exactly the weights `load_context` would read."""
    state = DigestState(run_id="demo", digest_id=DIGEST_ID, window_end=NOW)
    state.stories = _stories()
    state.source_scores = store.source_scores()
    state.entity_weights = store.entity_weights()
    state.topic_weights = store.topic_weights()
    return rank(state).stories


def _show(label: str, stories: list[Story]) -> None:
    print(f"\n{label}")
    for i, s in enumerate(stories, 1):
        print(f"  {i}. [{s.classification.category.value:<10} {s.score:.3f}] "
              f"{s.title[:52]:<52} — {s.publication}")


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(str(Path(tmp) / "demo.db"))

        # The join in `unapplied_feedback` needs the stories to have been in a digest --
        # feedback on a story the agent never sent is not something we should honour.
        store.record_digest(digest_id=DIGEST_ID, mode="normal", transport="demo",
                            story_count=len(FIXTURES), payload="{}", sent=True)
        store.record_digest_items(DIGEST_ID, [
            {"digest_id": DIGEST_ID, "story_id": sid, "rank": i, "title": title,
             "url": f"https://example.com/{sid}", "publication": pub, "entity": entity,
             "category": category.value, "score": 1.0}
            for i, (sid, title, pub, entity, category, _) in enumerate(FIXTURES, 1)
        ])

        before = _ranked(store)
        _show("BEFORE — no feedback, ranking on priors alone", before)

        # The reader's verdict: two regulatory items from Business Standard were noise,
        # the two Fortune India company items were what they wanted.
        inbox = [
            {"digest_id": DIGEST_ID, "story_id": "s1", "signal": "down", "message_id": "m1"},
            {"digest_id": DIGEST_ID, "story_id": "s2", "signal": "down", "message_id": "m2"},
            {"digest_id": DIGEST_ID, "story_id": "s3", "signal": "up", "message_id": "m3"},
            {"digest_id": DIGEST_ID, "story_id": "s4", "signal": "up", "message_id": "m4"},
        ]
        note = learn(store, fetch=lambda: inbox)

        after = _ranked(store)
        _show("AFTER  — same stories, same day, weights updated", after)

        print(f"\nfooter note: {note or '(none)'}")
        moved = before[0].id != after[0].id
        print("\nlead story changed: " + ("yes" if moved else "NO — the loop did nothing"))

        # Exemplars are the half that changes judgment rather than arithmetic; they are
        # invisible in the ranking above because they act on tomorrow's prompt.
        print("\nexemplars now injected into the classifier prompt:")
        for row in store.exemplars():
            print(f"  {row['label']:<7} {row['headline'][:64]}")

        store.close()
        return 0 if moved else 1


if __name__ == "__main__":
    raise SystemExit(main())
