"""The interrupt gate.

Every test here is really the same question asked four ways: is this worth pulling someone
out of what they are doing? An alerting system that answers "yes" too often is worse than
no alerting system, because it trains the reader to ignore the one that matters.
"""
from __future__ import annotations

import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from agent.nodes.breaking import MAX_PER_DAY, gate
from agent.state import DigestState
from agent.store.db import Store
from tests.helpers import make_story

IST = ZoneInfo("Asia/Kolkata")


@pytest.fixture
def store():
    with tempfile.TemporaryDirectory() as tmp:
        s = Store(str(Path(tmp) / "t.db"))
        yield s
        s.close()


def _state(*stories) -> DigestState:
    st = DigestState(run_id="t", digest_id="breaking-1", mode="breaking")
    st.stories = list(stories)
    return st


def _story(title: str, materiality: int):
    s = make_story(title, "Yes Bank")
    s.classification.materiality = materiality
    return s


def test_a_material_four_story_does_not_interrupt_anyone(store):
    """Materiality 4 is a good lead story. It is not a reason to interrupt a meeting."""
    st = gate(_state(_story("Axis Bank appoints new CFO", 4)), store, now=datetime(2026, 8, 25, 14, 0, tzinfo=IST))
    assert st.stories == []
    assert st.fatal is True


def test_a_licence_revocation_fires(store):
    st = gate(_state(_story("RBI cancels the banking licence of Yes Bank", 5)), store,
              now=datetime(2026, 8, 25, 14, 0, tzinfo=IST))
    assert len(st.stories) == 1
    assert st.fatal is False


def test_only_one_story_rides_an_interrupt(store):
    """Two urgent items in one email is a digest, and it reads like one."""
    st = gate(_state(_story("RBI cancels licence", 5), _story("Merger approved", 5)), store,
              now=datetime(2026, 8, 25, 14, 0, tzinfo=IST))
    assert len(st.stories) == 1


def test_nothing_fires_next_to_the_daily_send(store):
    """At 08:30 the digest is 30 minutes away and will carry the story. Interrupting now
    means the reader gets the same news twice before breakfast."""
    st = gate(_state(_story("RBI cancels licence", 5)), store,
              now=datetime(2026, 8, 25, 8, 30, tzinfo=IST))
    assert st.stories == []
    assert st.stats.get("breaking_suppressed_near_digest") == 1


def test_the_daily_cap_holds(store):
    for i in range(MAX_PER_DAY):
        store.record_digest(digest_id=f"breaking-{i}", mode="breaking", story_count=1,
                            payload="", sent=True, transport="gmail_api")
    st = gate(_state(_story("RBI cancels licence", 5)), store,
              now=datetime(2026, 8, 25, 14, 0, tzinfo=IST))
    assert st.stories == []
    assert st.stats.get("breaking_suppressed_daily_cap") == 1


def test_a_dry_run_does_not_consume_the_interrupt_budget(store):
    """Rehearsing the alert path must not make the real alert impossible."""
    for i in range(MAX_PER_DAY):
        store.record_digest(digest_id=f"breaking-{i}", mode="breaking", story_count=1,
                            payload="", sent=False, transport="dry_run")
    st = gate(_state(_story("RBI cancels licence", 5)), store,
              now=datetime(2026, 8, 25, 14, 0, tzinfo=IST))
    assert len(st.stories) == 1
