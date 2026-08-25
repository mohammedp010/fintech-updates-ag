"""Ranking and the two diversity constraints.

Both exist for the same rubric line -- "something a busy executive would actually read".
A digest where one bank owns every slot is a worse read than a shorter one.
"""
from __future__ import annotations

from agent.nodes.rank import rank
from agent.state import DigestState
from tests.helpers import NOW, make_story


def _state(stories) -> DigestState:
    st = DigestState(run_id="t", digest_id="t")
    st.window_end = NOW
    st.stories = stories
    return st


def test_one_entity_cannot_take_every_lead_slot():
    st = _state([make_story(f"HDFC Bank story {i}", "HDFC Bank") for i in range(8)])
    rank(st)
    entities = [s.classification.entity for s in st.stories]
    assert entities.count("HDFC Bank") <= 2


def test_also_noted_does_not_restate_the_lead():
    """Regression from a live run: "Also noted" carried four more rewrites of the Federal
    Bank story already leading the digest. Below-the-fold space is for what the lead did
    not cover; repeating it is worse than leaving the section empty."""
    stories = [make_story(f"Federal Bank angle {i}", "Federal Bank") for i in range(6)]
    stories += [
        make_story("Sebi drops Rs 3,912 crore probe against Axis Bank", "Axis Bank"),
        make_story("LIC gets RBI nod to raise HDFC Bank stake", "HDFC Bank"),
    ]
    st = _state(stories)
    rank(st)

    lead_entities = {s.classification.entity for s in st.stories}
    also_entities = [s.classification.entity for s in st.also_noted]
    assert not (lead_entities & set(also_entities)), "also-noted repeated a lead entity"
    assert len(also_entities) == len(set(also_entities)), "also-noted repeated itself"


def test_freshness_orders_two_otherwise_identical_stories():
    from datetime import timedelta
    old = make_story("Axis Bank appoints CFO", "Axis Bank",
                     published_at=NOW - timedelta(hours=20))
    new = make_story("Kotak Bank appoints CFO", "Kotak Mahindra Bank",
                     published_at=NOW - timedelta(hours=1))
    st = _state([old, new])
    rank(st)
    assert st.stories[0].classification.entity == "Kotak Mahindra Bank"


def test_score_breakdown_explains_every_rank():
    """A reviewer must be able to ask "why was this third?" and get an answer."""
    st = _state([make_story("RBI penalises Federal Bank", "Federal Bank")])
    rank(st)
    breakdown = st.stories[0].score_breakdown
    assert {"materiality", "source", "entity", "category", "freshness",
            "corroboration", "masthead", "penalty"} <= set(breakdown)
