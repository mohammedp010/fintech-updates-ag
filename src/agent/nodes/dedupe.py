"""Node 4: collapse the same real-world event reported by many outlets into one cluster.

Deliberately not embeddings. Torch is a heavy dependency and near-duplicate news headlines
are lexically close by construction -- outlets rewrite the same wire copy. Canonical-URL
hashing plus rapidfuzz token_set_ratio, gated on shared entities, is accurate here and
adds no install risk.
"""
from __future__ import annotations

import re

from rapidfuzz import fuzz

from ..config import get_matcher, load_policy
from ..models import Article, Cluster, DropReason
from ..state import DigestState

_NOISE = re.compile(r"\b(exclusive|update \d|breaking|live updates?|watch|video)\b", re.I)
_PUNCT = re.compile(r"[^\w\s]")

# Outlets rewrite the same wire copy with different shorthand -- "SBI eyes $10 billion"
# vs "SBI eyes $10 bn" scored 84 on token_set_ratio and escaped the 88 threshold as two
# separate stories. Expanding abbreviations before fuzzing fixes that without lowering
# the threshold, which would have started merging genuinely different stories.
_ABBREV = {
    "bn": "billion", "mn": "million", "trn": "trillion", "cr": "crore", "crs": "crore",
    "lk": "lakh", "lakhs": "lakh", "pc": "per cent", "percent": "per cent", "pct": "per cent",
    "yoy": "year on year", "qoq": "quarter on quarter", "fy": "fiscal",
    "govt": "government", "rbi": "reserve bank", "mkt": "market", "cos": "companies",
    "mfs": "mutual funds", "mf": "mutual fund", "bks": "banks",
}


def _normalize_title(title: str) -> str:
    words = _PUNCT.sub(" ", _NOISE.sub(" ", title.lower())).split()
    return " ".join(_ABBREV.get(w, w) for w in words)


# A salient amount is a strong event fingerprint: two outlets covering the same deal both
# quote the same figure even when they share almost no other wording. "SBI eyes $10 bn..."
# and "SBI To Garner Nearly $10 Billion...: SBI Chairman" score only 72 on token overlap
# -- below any threshold that doesn't also start merging unrelated stories -- but both
# reduce to (SBI, 10 billion).
_AMOUNT = re.compile(
    r"(?:rs\.?|inr|usd|\$|₹)?\s*(\d[\d,]*(?:\.\d+)?)\s*"
    r"(billion|bn|million|mn|trillion|trn|crore|cr|lakh|lk)\b",
    re.IGNORECASE,
)
_SCALE = {"bn": "billion", "mn": "million", "trn": "trillion", "cr": "crore", "lk": "lakh"}


def _amount_key(title: str) -> str | None:
    m = _AMOUNT.search(title)
    if not m:
        return None
    raw = m.group(1).replace(",", "")
    try:                                  # 10 / 10.0 / 10.00 must all key the same
        value = f"{float(raw):g}"
    except ValueError:
        value = raw
    scale = m.group(2).lower()
    return f"{value} {_SCALE.get(scale, scale)}"


def _elect(candidates: list[Article]) -> tuple[Article, list[Article]]:
    """Pick which outlet's version to show.

    Order: primary sources first (regulator/tier 1), then real publisher URLs over Google
    News redirects (whose targets we cannot resolve server-side), then the version with the
    most usable summary text, then the earliest to publish.
    """
    ranked = sorted(
        candidates,
        key=lambda a: (
            a.tier,
            a.via_aggregator,
            -len(a.summary),
            a.published_at.timestamp() if a.published_at else 0.0,
        ),
    )
    return ranked[0], ranked[1:]


def dedupe(state: DigestState) -> DigestState:
    policy = load_policy()["dedupe"]
    threshold = policy["title_similarity"]

    # Pass 1: exact canonical-URL collisions (same story, different tracking params).
    by_url: dict[str, list[Article]] = {}
    for article in state.articles:
        by_url.setdefault(article.canonical_url, []).append(article)

    # Pass 2: fuzzy title match, but only between articles sharing at least one entity.
    # The entity gate stops "SBI cuts rates" and "HDFC cuts rates" from merging on phrasing.
    #
    # The gate compares *subject* entities, not all of them. Regulator-action headlines are
    # near-identical by construction -- "RBI imposes Rs 2 crore penalty on Federal Bank for
    # KYC lapses" and the same sentence with Kotak in it score above any usable threshold --
    # so a gate that opens on the shared "Reserve Bank of India" merges two distinct
    # enforcement actions into one. Stories naming no bank at all (a plain RBI circular)
    # fall back to the full set, which is the only key they have.
    primary = set(get_matcher().primary_names)

    def _gate(article: Article) -> set[str]:
        subjects = {e for e in article.entities if e in primary}
        return subjects or set(article.entities)

    groups: list[list[Article]] = []
    keys: list[tuple[str, set[str]]] = []
    for members in by_url.values():
        head = members[0]
        norm = _normalize_title(head.title)
        entities = _gate(head)
        for idx, (existing_norm, existing_entities) in enumerate(keys):
            if not entities & existing_entities:
                continue
            if fuzz.token_set_ratio(norm, existing_norm) >= threshold:
                groups[idx].extend(members)
                break
        else:
            keys.append((norm, entities))
            groups.append(list(members))

    # Pass 3: same entity, same headline figure. Catches rewrites that share the fact but
    # not the phrasing -- the case fuzzy matching provably cannot reach without also
    # merging genuinely different stories.
    # Index on *every* subject entity in the headline, not one representative: two outlets
    # rarely name the same set ("...as RBI swap window nears end" vs "...: SBI Chairman"),
    # so a single-entity key would never collide even when both stories are about SBI.
    #
    # Regulators are excluded from the key. They are the actor, not the subject, and
    # keying on them merges stories that merely share a regulator and a round number:
    # "RBI fines Federal Bank Rs 2 crore" and "RBI fines Kotak Rs 2 crore" both key on
    # (Reserve Bank of India, 2 crore) and collapse into one -- a factual error in the
    # digest, and a worse failure than leaving a genuine duplicate uncollapsed.
    primary = set(get_matcher().primary_names)
    merged: list[list[Article]] = []
    amount_index: dict[tuple[str, str], int] = {}
    for group in groups:
        head = group[0]
        amount = _amount_key(head.title)
        subjects = [e for e in head.entities if e in primary]
        keys_here = [(e, amount) for e in subjects] if amount else []
        hit = next((amount_index[k] for k in keys_here if k in amount_index), None)
        if hit is not None:
            merged[hit].extend(group)
            continue
        target = len(merged)
        for k in keys_here:
            amount_index.setdefault(k, target)
        merged.append(group)
    groups = merged

    clusters: list[Cluster] = []
    duplicates = 0
    for group in groups:
        canonical, others = _elect(group)
        duplicates += len(others)
        clusters.append(Cluster(key=canonical.id, canonical=canonical, others=others))

    state.clusters = clusters
    state.drop(DropReason.DUPLICATE, duplicates)
    state.note("clusters", len(clusters))
    return state
