"""Node 8: score, cap, and enforce diversity.

score = materiality x source_score x entity_weight x category_weight x freshness x penalties

Every multiplier except materiality and freshness is *learned* — which is what makes the
same story rank differently next month than it does today. The breakdown is kept on each
story so a reviewer can ask "why was this third?" and get a real answer.
"""
from __future__ import annotations

import functools
import math
from datetime import datetime, timezone
from urllib.parse import urlsplit

from ..config import load_policy, load_sources
from ..models import DropReason
from ..state import DigestState


@functools.lru_cache(maxsize=1)
def _reputable() -> frozenset[str]:
    """Domains we recognise, from the ranking allowlist plus every configured feed."""
    policy = load_policy()["ranking"]
    domains = {d.lower().removeprefix("www.") for d in policy.get("reputable_domains", [])}
    for feed in load_sources().get("feeds", []):
        host = urlsplit(feed.get("url", "")).netloc.lower().removeprefix("www.")
        if host:
            domains.add(host)
    return frozenset(domains)


def _masthead(article) -> float:
    """Discount an unrecognised outlet reached through Google News."""
    if not article.via_aggregator:
        return 1.0
    domain = (article.source_domain or urlsplit(article.canonical_url).netloc).lower()
    domain = domain.removeprefix("www.")
    if any(domain == d or domain.endswith("." + d) for d in _reputable()):
        return 1.0
    return load_policy()["ranking"].get("unknown_aggregator_factor", 0.6)


def _freshness(published: datetime | None, now: datetime, half_life_hours: float) -> float:
    """Exponential decay. A story from 20 hours ago is worth about half one from an hour ago."""
    if published is None:
        return 0.5
    age_hours = max(0.0, (now - published).total_seconds() / 3600.0)
    return math.pow(0.5, age_hours / half_life_hours)


def rank(state: DigestState) -> DigestState:
    policy = load_policy()
    digest_cfg = policy["digest"]
    categories = policy["categories"]
    half_life = policy["ranking"]["freshness_half_life_hours"]
    now = state.window_end or datetime.now(timezone.utc)

    for story in state.stories:
        article = story.cluster.canonical
        cat = story.classification.category.value

        materiality = story.classification.materiality / 5.0
        source_score = state.source_scores.get(article.publication, 1.0)
        entity_weight = state.entity_weights.get(story.classification.entity or "", 1.0)
        # Learned topic weight overrides the config default once feedback exists.
        category_weight = state.topic_weights.get(
            cat, categories.get(cat, {}).get("weight", 1.0)
        )
        freshness = _freshness(article.published_at, now, half_life)

        # Corroboration: several outlets carrying it is weak evidence it matters.
        corroboration = 1.0 + min(0.15, 0.03 * (story.cluster.outlet_count - 1))

        penalty = 1.0
        if article.published_estimated:
            penalty *= 0.85          # we guessed the date; trust it less
        if not story.grounded:
            penalty *= 0.70          # summary failed the grounding check
        if article.via_aggregator:
            penalty *= 0.90          # link goes via Google News, not the publisher
        masthead = _masthead(article)
        penalty *= masthead

        score = (
            materiality * source_score * entity_weight
            * category_weight * freshness * corroboration * penalty
        )
        story.score = round(score, 5)
        story.score_breakdown = {
            "materiality": round(materiality, 3),
            "source": round(source_score, 3),
            "entity": round(entity_weight, 3),
            "category": round(category_weight, 3),
            "freshness": round(freshness, 3),
            "corroboration": round(corroboration, 3),
            "masthead": round(masthead, 3),
            "penalty": round(penalty, 3),
        }

    ordered = sorted(state.stories, key=lambda s: s.score, reverse=True)

    # Diversity: cap stories per entity so one busy bank can't take the whole digest.
    lead: list = []
    overflow: list = []
    per_entity: dict[str, int] = {}
    max_per_entity = digest_cfg["max_per_entity"]
    min_score = digest_cfg["min_score"]

    for story in ordered:
        if story.score < min_score:
            state.drop(DropReason.LOW_SCORE)
            overflow.append(story)
            continue
        entity = story.classification.entity or story.cluster.canonical.publication
        if per_entity.get(entity, 0) >= max_per_entity:
            state.drop(DropReason.ENTITY_CAP)
            overflow.append(story)
            continue
        if len(lead) >= digest_cfg["max_stories"]:
            overflow.append(story)
            continue
        per_entity[entity] = per_entity.get(entity, 0) + 1
        lead.append(story)

    state.stories = lead
    state.note("ranked", len(lead))

    # "Also noted" earns its place by covering what the lead six did NOT. Left unfiltered
    # it fills with the same event the lead already carries -- one live run produced four
    # rewrites of a single Federal Bank story below the fold, which is worse than an empty
    # section. So: skip entities already in the lead, and at most one line per entity.
    lead_entities = {
        s.classification.entity or s.cluster.canonical.publication for s in lead
    }
    also: list = []
    seen_entities: set[str] = set()
    for story in overflow:
        entity = story.classification.entity or story.cluster.canonical.publication
        if entity in lead_entities or entity in seen_entities:
            continue
        seen_entities.add(entity)
        also.append(story)
        if len(also) >= digest_cfg["max_also_noted"]:
            break

    state.also_noted = also
    state.stats["also_noted"] = len(also)
    return state
