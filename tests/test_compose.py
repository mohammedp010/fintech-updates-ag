"""What the recipient actually sees."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from agent.models import Digest, SourceHealth
from agent.nodes.compose import subject_line

NOW = datetime(2026, 8, 25, 9, 0, tzinfo=timezone.utc)


def _digest(health) -> Digest:
    return Digest(digest_id="d", generated_at=NOW, window_start=NOW - timedelta(hours=24),
                  window_end=NOW, source_health=health)


def _ok(n: int):
    return [SourceHealth(source_id=str(i), name=str(i), ok=True, items=5) for i in range(n)]


def _down(n: int):
    return [SourceHealth(source_id=f"d{i}", name=f"d{i}", ok=False, error="refused")
            for i in range(n)]


def test_a_genuinely_quiet_day_says_so():
    assert "quiet morning" in subject_line(_digest(_ok(32)))


def test_an_empty_digest_with_an_outage_does_not_claim_a_quiet_day():
    """Regression: an empty digest read "a quiet morning" while a third of the feeds were
    refusing connections. The subject line is the only part some recipients read, and
    "nothing happened" is a different claim from "we could not tell"."""
    subject = subject_line(_digest(_ok(21) + _down(11)))
    assert "quiet" not in subject
    assert "11 sources down" in subject
