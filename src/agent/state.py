"""Graph state. One mutable object threaded through every node."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, Field

from .models import Article, Cluster, Digest, DropReason, SourceHealth, Story


class DigestState(BaseModel):
    """State for the daily/breaking graph.

    `drops` is deliberately a first-class field: every item that doesn't make the digest
    records why. It is what makes a run explainable after the fact, and it is the raw
    material for the weekly self-critique.
    """
    model_config = {"arbitrary_types_allowed": True}

    run_id: str
    mode: str = "normal"                 # normal | breaking
    digest_id: str = ""

    window_start: Optional[datetime] = None
    window_end: Optional[datetime] = None
    catching_up: bool = False

    articles: list[Article] = Field(default_factory=list)
    clusters: list[Cluster] = Field(default_factory=list)
    stories: list[Story] = Field(default_factory=list)
    also_noted: list[Story] = Field(default_factory=list)
    digest: Optional[Digest] = None

    source_health: list[SourceHealth] = Field(default_factory=list)
    # in-window items that were genuinely evaluated -- the seen-set, written only on a
    # real send so that a dry run can never suppress tomorrow's news.
    seen_candidates: list[dict] = Field(default_factory=list)
    drops: dict[str, int] = Field(default_factory=dict)
    stats: dict[str, int] = Field(default_factory=dict)
    errors: list[str] = Field(default_factory=list)

    # learned signals, loaded once at the top of the run
    source_scores: dict[str, float] = Field(default_factory=dict)
    entity_weights: dict[str, float] = Field(default_factory=dict)
    topic_weights: dict[str, float] = Field(default_factory=dict)
    exemplars: list[dict[str, str]] = Field(default_factory=list)
    learning_note: str = ""

    # rendered artefacts -- filled by compose/deliver, persisted by record
    subject: str = ""
    html: str = ""
    text: str = ""
    transport: str = ""          # gmail_api | smtp | dry_run | file | none
    sent: bool = False
    output_path: str = ""

    send_at_override: Optional[datetime] = None
    fatal: bool = False

    def drop(self, reason: DropReason, n: int = 1) -> None:
        self.drops[reason.value] = self.drops.get(reason.value, 0) + n

    def note(self, key: str, n: int) -> None:
        self.stats[key] = n
