"""The loop that makes tomorrow's digest different from today's.

Feedback arrives as email. Every story in the digest carries 👍/👎 `mailto:` links with a
prefilled subject (`FEEDBACK <digest_id> <story_id> up`), so a reply from the executive's
phone is the whole capture mechanism -- no web server, no click tracker, no extra service
to keep alive. The agent reads its own inbox with the Gmail credentials it already holds.

Four things move, and all four are inspectable in SQLite:

* **source_stats** — Beta-Bernoulli per publication. The shrinkage prior means one angry
  thumbs-down doesn't nuke an outlet; sustained feedback does.
* **entity_weights** — EWMA. Entities the reader engages with rise; entities ignored for
  two weeks decay back toward neutral, so the digest tracks attention rather than
  accumulating it forever.
* **topic_weights** — same idea per category, which is how "I don't care about product
  launches" becomes a ranking fact instead of a config edit.
* **exemplars** — a 👎'd headline becomes a *negative few-shot injected into tomorrow's
  classifier prompt*. This is the part that changes the agent's judgment rather than just
  its arithmetic, and it does so without fine-tuning anything.

The resulting one-line note is written to `kv` and rendered in the email footer, so the
loop is visible to the reader without anyone opening the database.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from ..store.db import Store

log = logging.getLogger(__name__)

ENTITY_ALPHA = 0.25      # EWMA responsiveness
DECAY_DAYS = 14
UP, DOWN = 1.15, 0.80    # per-signal targets the EWMA moves toward


def _ewma(current: float, target: float, alpha: float = ENTITY_ALPHA) -> float:
    return round((1 - alpha) * current + alpha * target, 4)


def _clamp(value: float, lo: float = 0.5, hi: float = 1.6) -> float:
    """Bound the learned multipliers. An unbounded loop eventually eats the digest."""
    return max(lo, min(hi, value))


def learn(store: Store, fetch=None) -> str:
    """Ingest feedback and update weights. Returns a human-readable note (may be empty)."""
    if fetch is None:
        from ..tools.gmail import fetch_feedback as fetch

    # 1. Pull replies. Idempotent on Gmail message id, so re-running is free.
    new = 0
    for item in fetch():
        if store.add_feedback(item["digest_id"], item["story_id"],
                              item["signal"], item["message_id"]):
            new += 1
    log.info("%d new feedback signals", new)

    rows = store.unapplied_feedback()
    if not rows:
        return ""

    entity_w = store.entity_weights()
    topic_w = store.topic_weights()
    pubs: dict[str, list[int]] = {}

    for row in rows:
        signal = row["signal"]
        publication, entity, category = row["publication"], row["entity"], row["category"]

        if publication:
            store.bump_source(publication, signal)
            up, down = pubs.setdefault(publication, [0, 0])
            pubs[publication] = [up + (signal == "up"), down + (signal == "down")]

        target = UP if signal == "up" else DOWN
        if entity:
            entity_w[entity] = _clamp(_ewma(entity_w.get(entity, 1.0), target))
            store.set_entity_weight(entity, entity_w[entity], engaged=True)
        if category:
            topic_w[category] = _clamp(_ewma(topic_w.get(category, 1.0), target))
            store.set_topic_weight(category, topic_w[category])

        # 2. The part that changes judgment, not just arithmetic: a rejected headline
        #    becomes a negative example in tomorrow's classifier prompt.
        if signal == "down" and row["title"]:
            store.add_exemplar(row["title"], "reject", "reader marked not useful")
        elif signal == "up" and row["title"]:
            store.add_exemplar(row["title"], "keep", "reader marked useful")

    _decay_stale_entities(store, entity_w)
    store.set_kv("feedback_applied_through", datetime.now(timezone.utc).isoformat())

    note = _note(rows, pubs, entity_w, topic_w)
    store.set_kv("learning_note", note)
    return note


def _decay_stale_entities(store: Store, weights: dict[str, float]) -> None:
    """Pull long-ignored entities back toward neutral.

    Without this the loop only ever ratchets: an entity boosted once in March still leads
    the digest in November. Attention is the signal, and attention decays.
    """
    cutoff = datetime.now(timezone.utc).timestamp() - DECAY_DAYS * 86400
    for row in store._conn.execute(
        "SELECT entity, weight, last_engaged_at FROM entity_weights"
    ):
        last = row["last_engaged_at"]
        if not last:
            continue
        try:
            when = datetime.fromisoformat(last).timestamp()
        except ValueError:
            continue
        if when < cutoff and abs(row["weight"] - 1.0) > 0.02:
            store.set_entity_weight(row["entity"], _ewma(row["weight"], 1.0, 0.3))


def _note(rows, pubs: dict, entity_w: dict, topic_w: dict) -> str:
    """One line for the email footer. Proof the loop closed, without opening the DB."""
    ups = sum(1 for r in rows if r["signal"] == "up")
    downs = len(rows) - ups
    parts: list[str] = []

    # Report each publication once, on its *net* signal -- an outlet that got one 👍 and
    # one 👎 hasn't moved, and saying both would read as the agent contradicting itself.
    net = {pub: (u - d, u, d) for pub, (u, d) in pubs.items()}
    ranked = sorted(net.items(), key=lambda kv: kv[1][0])
    if ranked and ranked[0][1][0] < 0:
        pub, (_, _, d) = ranked[0]
        parts.append(f"down-weighted {pub} ({d}×👎)")
    if ranked and ranked[-1][1][0] > 0 and ranked[-1][0] != (ranked[0][0] if parts else None):
        pub, (_, u, _) = ranked[-1]
        parts.append(f"raised {pub} ({u}×👍)")

    movers = sorted(topic_w.items(), key=lambda kv: -abs(kv[1] - 1.0))
    if movers and abs(movers[0][1] - 1.0) > 0.02:
        cat, w = movers[0]
        parts.append(f"{'more' if w > 1 else 'less'} {cat.replace('_', ' ')}")

    if not parts:
        return f"Tuned overnight on {ups}👍/{downs}👎."
    return f"Tuned overnight on {ups}👍/{downs}👎: " + ", ".join(parts) + "."
