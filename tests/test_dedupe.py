"""Clustering: the same real-world event, told three ways.

The measurements in the docstrings are from real headlines in a live run, not invented --
they are the evidence for why pass 3 exists and why the LLM's `event_key` is still needed.
"""
from __future__ import annotations

from rapidfuzz import fuzz

from agent.nodes.dedupe import _amount_key, _normalize_title, dedupe
from agent.state import DigestState
from tests.helpers import make_article


def test_amount_key_normalizes_scale_and_formatting():
    assert _amount_key("SBI eyes $10 bn from NRIs") == "10 billion"
    assert _amount_key("SBI To Garner Nearly $10 Billion") == "10 billion"
    assert _amount_key("Rs 1,250 crore penalty") == "1250 crore"
    assert _amount_key("Rs 2.50 crore fine on Federal Bank") == "2.5 crore"
    assert _amount_key("RBI issues new KYC circular") is None


def test_integer_amounts_do_not_lose_trailing_zeros():
    """`"10".rstrip("0")` gave "1 billion" -- an order-of-magnitude error in a key used
    to decide whether two stories are the same story."""
    assert _amount_key("$10 bn") == "10 billion"
    assert _amount_key("$100 million") == "100 million"


def test_abbreviations_are_expanded_before_fuzzing():
    assert _normalize_title("SBI eyes $10 bn") == _normalize_title("SBI eyes $10 billion")


def test_amount_pass_merges_what_fuzzy_matching_cannot():
    """These two are the same story. token_set_ratio scores them ~72 -- below any
    threshold that does not also merge genuinely different stories (an RBI fine on
    Federal Bank vs one on Kotak scores ~77). Hence the entity+amount pass."""
    a = "SBI eyes $10 bn from NRIs, foreign investors as RBI swap window nears end"
    b = "SBI To Garner Nearly $10 Billion From NRIs, Foreign Investors: SBI Chairman"
    assert fuzz.token_set_ratio(_normalize_title(a), _normalize_title(b)) < 88

    state = DigestState(run_id="t", digest_id="t")
    first, second = make_article(a), make_article(b, publication="Business Standard")
    first.entities = ["State Bank of India", "Reserve Bank of India"]
    second.entities = ["State Bank of India"]
    state.articles = [first, second]

    dedupe(state)
    assert len(state.clusters) == 1
    assert state.clusters[0].outlet_count == 2


def test_entity_gate_keeps_different_banks_apart():
    """Identical phrasing, different subject. Merging these would be a factual error."""
    state = DigestState(run_id="t", digest_id="t")
    a = make_article("RBI imposes Rs 2 crore penalty on Federal Bank for KYC lapses")
    b = make_article("RBI imposes Rs 2 crore penalty on Kotak Mahindra Bank for KYC lapses")
    a.entities = ["Federal Bank", "Reserve Bank of India"]
    b.entities = ["Kotak Mahindra Bank", "Reserve Bank of India"]
    state.articles = [a, b]

    dedupe(state)
    assert len(state.clusters) == 2, "two different banks were fined; that is two stories"


def test_canonical_url_collisions_collapse_first():
    state = DigestState(run_id="t", digest_id="t")
    url = "https://economictimes.indiatimes.com/story-a"
    for pub in ("Economic Times", "ET BFSI"):
        art = make_article("Axis Bank appoints new CFO", url=url, publication=pub)
        art.entities = ["Axis Bank"]
        state.articles.append(art)

    dedupe(state)
    assert len(state.clusters) == 1
