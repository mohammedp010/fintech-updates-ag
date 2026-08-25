"""Domain models. Everything that crosses a node boundary is validated here."""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field, field_validator


class Category(str, Enum):
    REGULATORY = "regulatory"
    ENFORCEMENT = "enforcement"
    MA = "ma"
    LEADERSHIP = "leadership"
    CREDIT_QUALITY = "credit_quality"
    CAPITAL = "capital"
    RESULTS = "results"
    PRODUCT = "product"
    TECHNOLOGY = "technology"
    PEOPLE = "people"
    OTHER = "other"


class DropReason(str, Enum):
    """Why an item didn't make it. Logged for every drop so a run is fully explainable."""
    OUT_OF_WINDOW = "out_of_window"
    ALREADY_SEEN = "already_seen"
    NO_ENTITY = "no_entity_match"
    GENERAL_MARKET = "general_market"
    CONFERENCE = "conference"
    PROMOTIONAL = "promotional"
    PRICE_ONLY = "price_movement_only"
    NOT_RELEVANT = "classifier_not_relevant"
    LOW_SCORE = "below_score_threshold"
    UNGROUNDED = "summary_not_grounded"
    DUPLICATE = "duplicate_of_cluster"
    ENTITY_CAP = "entity_diversity_cap"
    SERVICE_JOURNALISM = "service_journalism"
    ROUTINE_OPERATIONAL = "routine_operational"
    CLASSIFY_FAILED = "classifier_failed"


class Article(BaseModel):
    """A raw item from a feed, after normalization."""
    url: str
    canonical_url: str
    title: str
    summary: str = ""
    body: str = ""
    publication: str
    source_id: str
    tier: int = 2
    published_at: Optional[datetime] = None
    fetched_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    published_estimated: bool = False   # True when we fell back to feed order
    paywalled: bool = False
    language: str = "en"
    via_aggregator: bool = False   # link is a Google News redirect, not a publisher URL
    source_domain: str = ""

    # populated downstream
    entities: list[str] = Field(default_factory=list)
    price_flagged: bool = False
    drop_reason: Optional[DropReason] = None

    @field_validator("title", "summary", mode="before")
    @classmethod
    def _clean(cls, v: str) -> str:
        return " ".join((v or "").split())

    @property
    def id(self) -> str:
        return hashlib.sha256(self.canonical_url.encode()).hexdigest()[:16]

    @property
    def text_for_grounding(self) -> str:
        return f"{self.title} {self.summary} {self.body}"


class Classification(BaseModel):
    """Structured output from the relevance classifier. One per article."""
    relevant: bool
    entity: Optional[str] = None
    category: Category = Category.OTHER
    materiality: int = Field(ge=1, le=5, default=1)
    reason: str = ""
    # Slug naming the underlying event. Lets two rewrites that share no wording
    # collapse into one story -- the merge that lexical similarity cannot reach.
    event_key: str = ""

    @field_validator("materiality", mode="before")
    @classmethod
    def _coerce(cls, v):
        try:
            return max(1, min(5, int(v)))
        except (TypeError, ValueError):
            return 1

    @field_validator("category", mode="before")
    @classmethod
    def _cat(cls, v):
        # `class Category(str, Enum)` stringifies as "Category.REGULATORY", not
        # "regulatory" -- so an already-valid member must short-circuit, or every
        # internally-constructed Classification silently collapses to OTHER.
        if isinstance(v, Category):
            return v
        try:
            return Category(str(v).strip().lower())
        except ValueError:
            return Category.OTHER


class Cluster(BaseModel):
    """One real-world event, possibly reported by many outlets."""
    key: str
    canonical: Article
    others: list[Article] = Field(default_factory=list)

    @property
    def outlet_count(self) -> int:
        return 1 + len({a.publication for a in self.others})

    @property
    def all_publications(self) -> list[str]:
        seen, out = set(), []
        for a in [self.canonical, *self.others]:
            if a.publication not in seen:
                seen.add(a.publication)
                out.append(a.publication)
        return out


class Story(BaseModel):
    """A cluster that survived classification and is a candidate for the digest."""
    cluster: Cluster
    classification: Classification
    synopsis: str = ""
    why_it_matters: str = ""
    score: float = 0.0
    score_breakdown: dict[str, float] = Field(default_factory=dict)
    grounded: bool = True

    @property
    def id(self) -> str:
        return self.cluster.canonical.id

    @property
    def title(self) -> str:
        return self.cluster.canonical.title

    @property
    def url(self) -> str:
        return self.cluster.canonical.canonical_url

    @property
    def publication(self) -> str:
        return self.cluster.canonical.publication


class SourceHealth(BaseModel):
    source_id: str
    name: str
    ok: bool
    items: int = 0
    error: Optional[str] = None
    skipped_open_circuit: bool = False


class Digest(BaseModel):
    """The thing that gets sent."""
    digest_id: str
    generated_at: datetime
    window_start: datetime
    window_end: datetime
    stories: list[Story] = Field(default_factory=list)
    also_noted: list[Story] = Field(default_factory=list)
    source_health: list[SourceHealth] = Field(default_factory=list)
    learning_note: str = ""
    mode: str = "normal"           # normal | quiet | degraded | breaking
    catching_up: bool = False
    stats: dict[str, int] = Field(default_factory=dict)

    @property
    def sources_ok(self) -> int:
        return sum(1 for s in self.source_health if s.ok)

    @property
    def sources_total(self) -> int:
        return len(self.source_health)

    @property
    def has_outage(self) -> bool:
        return self.sources_total > 0 and self.sources_ok < self.sources_total
