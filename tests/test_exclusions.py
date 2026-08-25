"""The brief's three exclusions, as executable rules.

The case that decides the grade is the first one. "HDFC Bank shares fall 4% after CEO
resigns" contains every keyword a naive price filter looks for, and it is the most
important story of the day. So the price rule is *soft*: it flags, and the classifier
decides whether the price move is the story or merely its context. A market wrap has no
such context, and is a hard drop.
"""
from __future__ import annotations

import pytest

from agent.models import DropReason
from agent.nodes.prefilter import screen
from tests.helpers import make_article

# (headline, must_survive_prefilter, must_be_price_flagged)
PRICE_CASES = [
    ("HDFC Bank shares fall 4% after CEO Sashidhar Jagdishan resigns", True, True),
    ("Axis Bank stock jumps 6% as RBI approves promoter stake increase", True, True),
    ("Kotak Mahindra Bank shares hit 52-week high", True, True),
]

HARD_DROPS = [
    ("Sensex ends higher; Nifty holds 26,400 as banking stocks rally",
     DropReason.GENERAL_MARKET),
    ("Nifty Bank outlook: key levels to watch this week", DropReason.GENERAL_MARKET),
    ("HDFC Bank CEO to speak at the Global Fintech Fest 2026 summit",
     DropReason.CONFERENCE),
    ("ICICI Bank wins 'Best Private Bank' at the annual banking awards",
     DropReason.CONFERENCE),
]


@pytest.mark.parametrize("title,survives,flagged", PRICE_CASES)
def test_price_context_survives_prefilter(title, survives, flagged):
    """A price move mentioned as context must reach the classifier, not die at the regex."""
    keep, reason, price_flagged = screen(make_article(title))
    assert keep is survives, f"prefilter dropped {title!r} with {reason}"
    assert price_flagged is flagged


@pytest.mark.parametrize("title,expected", HARD_DROPS)
def test_general_market_and_conference_are_hard_drops(title, expected):
    keep, reason, _ = screen(make_article(title))
    assert keep is False
    assert reason is expected


def test_promotional_domain_is_dropped_regardless_of_headline():
    """A perfectly-worded headline off a syndication scraper is still a press release."""
    article = make_article(
        "SBI announces strategic partnership to transform digital lending",
        url="https://www.stocktitan.net/news/SBI/partnership.html",
        source_domain="stocktitan.net",
    )
    keep, reason, _ = screen(article)
    assert keep is False
    assert reason is DropReason.PROMOTIONAL


def test_substantive_story_with_no_price_language_passes_clean():
    keep, reason, flagged = screen(
        make_article("RBI imposes Rs 2 crore penalty on Federal Bank for KYC lapses")
    )
    assert (keep, reason, flagged) == (True, None, False)


def test_award_as_a_verb_is_not_conference_coverage():
    """Regression: a bare `awards?` pattern hard-dropped "RBI awards licence to ..." --
    a licensing decision, which is exactly the high-signal regulatory news we exist for."""
    keep, reason, _ = screen(
        make_article("RBI awards payments bank licence to Jio Financial Services")
    )
    assert keep is True, f"licensing story dropped as {reason}"
