"""The anti-hallucination gate.

The failure that matters in a briefing is not clumsy prose, it is a confidently invented
number. An executive who reads "RBI fined the bank Rs 5 crore" and repeats it in a meeting
has been actively harmed by the agent.
"""
from __future__ import annotations

from agent.nodes.classify import _is_grounded

SOURCE = (
    "The Reserve Bank of India imposed a monetary penalty of Rs 2.5 crore on Federal Bank "
    "for non-compliance with KYC directions, following a statutory inspection for the year "
    "ended 31 March 2026."
)


def test_paraphrase_is_grounded():
    assert _is_grounded("The RBI fined Federal Bank Rs 2.5 crore over KYC lapses.", SOURCE)


def test_invented_figure_is_rejected():
    assert not _is_grounded("The RBI fined Federal Bank Rs 25 crore over KYC lapses.", SOURCE)


def test_number_absent_from_source_is_rejected():
    assert not _is_grounded("The penalty affects 1.2 million accounts.", SOURCE)


def test_small_integers_are_ignored():
    """"Two directors resigned" must not fail the gate on the digit 2 -- small ints are
    everywhere and the false-positive rate would gut the digest."""
    assert _is_grounded("The bank named 3 new independent directors.", SOURCE)


def test_thousands_separators_do_not_cause_false_rejection():
    assert _is_grounded("A Rs 3,912 crore probe", "Sebi drops Rs 3912 crore probe")
