"""Node 3: deterministic filtering. No LLM calls happen here.

This node exists for three reasons, in order of importance:
  1. The brief's exclusion rules become *auditable* -- they live as named regexes in
     config/policy.yaml, not as vibes buried in a prompt.
  2. It kills ~70% of items before any token is spent.
  3. Every drop is attributed to a reason, so a run can be explained after the fact.

The subtle part is price movement. A naive keyword filter on "shares fall" drops
"HDFC Bank shares fall 4% after CEO resigns" -- the most important story of the day.
So price patterns only *flag*; the classifier decides whether the price move is the
story or merely the context. Market-wrap, conference and promo patterns are hard drops
because no amount of context makes "Sensex ends higher" worth an executive's morning.
"""
from __future__ import annotations

import re
from datetime import timedelta
from typing import Any
from urllib.parse import urlsplit

from ..config import get_matcher, load_policy
from ..models import Article, DropReason
from ..state import DigestState
from ..store.db import Store

# Sector vocabulary: lets a regulator story with no named bank still qualify.
_SECTOR = re.compile(
    r"\b(bank|banking|lender|lending|nbfc|mutual fund|asset management|amc|"
    r"credit|deposit|loan|npa|capital adequacy|basel|payments?|fintech|"
    r"microfinance|insurance|savings|current account|upi)\w*\b",
    re.IGNORECASE,
)


def _compile(policy: dict[str, Any]) -> dict[str, dict]:
    out = {}
    for name, rule in policy["exclude"].items():
        out[name] = {
            "hard": rule.get("hard", True),
            "patterns": [re.compile(p, re.IGNORECASE) for p in rule.get("patterns", [])],
            "domains": {d.lower() for d in rule.get("domains", [])},
        }
    return out


_RULES: dict[str, dict] | None = None


def _rules() -> dict[str, dict]:
    global _RULES
    if _RULES is None:
        _RULES = _compile(load_policy())
    return _RULES


def _domain(article: Article) -> str:
    return article.source_domain or urlsplit(article.canonical_url).netloc.lower()


_REASONS = {
    "general_market": DropReason.GENERAL_MARKET,
    "conference": DropReason.CONFERENCE,
    "promotional": DropReason.PROMOTIONAL,
    "service_journalism": DropReason.SERVICE_JOURNALISM,
    "routine_operational": DropReason.ROUTINE_OPERATIONAL,
}


def screen(article: Article) -> tuple[bool, DropReason | None, bool]:
    """(keep, drop_reason, price_flagged) for a single article. Pure -- unit-testable."""
    text = f"{article.title} {article.summary}"
    price_flagged = False

    for name, rule in _rules().items():
        if rule["domains"] and _domain(article) in rule["domains"]:
            return False, _REASONS.get(name, DropReason.PROMOTIONAL), price_flagged
        if any(p.search(text) for p in rule["patterns"]):
            if rule["hard"]:
                return False, _REASONS.get(name, DropReason.NOT_RELEVANT), price_flagged
            price_flagged = True          # soft: defer the call to the classifier
    return True, None, price_flagged


def prefilter(state: DigestState, store: Store) -> DigestState:
    matcher = get_matcher()
    kept: list[Article] = []

    # Batch the "have we already sent this?" lookup rather than querying per article.
    seen = store.seen_ids([a.id for a in state.articles])

    for article in state.articles:
        if article.id in seen:
            state.drop(DropReason.ALREADY_SEEN)
            continue

        # Window. An estimated date is not trusted to admit an item, only to exclude it:
        # if we had to guess, we require the guess to be inside the window AND we keep the
        # `estimated` flag so ranking can discount it.
        published = article.published_at
        if published is None:
            state.drop(DropReason.OUT_OF_WINDOW)
            continue
        if not (state.window_start <= published <= state.window_end + timedelta(minutes=30)):
            state.drop(DropReason.OUT_OF_WINDOW)
            continue

        entities = matcher.match(f"{article.title} {article.summary}")
        if not entities:
            state.drop(DropReason.NO_ENTITY)
            continue
        # A regulator-only story qualifies only if it is actually about the sector --
        # otherwise every RBI note on state government securities lands in the digest.
        if matcher.is_institution_only(entities) and not _SECTOR.search(
            f"{article.title} {article.summary}"
        ):
            state.drop(DropReason.NO_ENTITY)
            continue

        # From here the item is a real candidate: in window, about a watched entity.
        # Record it in the seen-set whatever the screen decides, so a reprint tomorrow
        # doesn't get re-evaluated. Out-of-window and no-entity items are deliberately
        # NOT recorded -- an item that arrives at 23:55 must still be eligible tomorrow.
        state.seen_candidates.append({
            "id": article.id, "canonical_url": article.canonical_url,
            "title": article.title, "publication": article.publication,
            "source_id": article.source_id,
            "published_at": published.isoformat(), "cluster_key": None,
        })

        keep, reason, price_flagged = screen(article)
        if not keep:
            state.drop(reason or DropReason.NOT_RELEVANT)
            continue

        article.entities = entities
        article.price_flagged = price_flagged
        kept.append(article)

    state.articles = kept
    state.note("after_prefilter", len(kept))
    return state
