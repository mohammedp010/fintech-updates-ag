"""Feed normalisation. Every case here was observed in a live pull, not imagined."""
from __future__ import annotations

from datetime import timezone

from agent.tools.feeds import _display_name, canonicalize, parse_date, strip_html, to_articles


def test_tracking_params_are_stripped_so_dedupe_can_hash_on_url():
    a = canonicalize("https://www.livemint.com/companies/story?utm_source=x&id=7&fbclid=z")
    b = canonicalize("https://livemint.com/companies/story?id=7#top")
    assert a == b == "https://livemint.com/companies/story?id=7"


def test_entities_are_decoded_twice():
    """Feeds double-escape freely. One unescape pass left `&nbsp;` sitting in the body of
    a delivered email."""
    assert strip_html("AT&amp;amp;T &amp;nbsp; <b>bold</b>") == "AT&T bold"


def test_rbi_dates_without_a_timezone_still_parse():
    """RBI publishes `Tue, 25 Aug 2026 19:05:00` -- invalid RFC-822, so feedparser returns
    None. Without the dateutil fallback every regulator story, the highest-signal items we
    carry, silently drops out of the 24h window."""
    dt, estimated = parse_date({"published": "Tue, 25 Aug 2026 19:05:00"})
    assert estimated is False
    assert dt is not None and dt.tzinfo is not None
    assert dt.astimezone(timezone.utc).hour == 13      # 19:05 IST -> 13:35 UTC


def test_undated_entry_is_flagged_rather_than_guessed():
    dt, estimated = parse_date({"title": "no date here"})
    assert (dt, estimated) == (None, True)


def test_bare_hostname_becomes_a_publication_name():
    """Google News sometimes puts the host in <source><title>; the brief asks for a
    publication name, and "bfsi.economictimes.indiatimes.com" is not one."""
    assert _display_name("bfsi.economictimes.indiatimes.com", "", "Unknown") == "ET BFSI"
    assert _display_name("", "livemint.com", "Unknown") == "Mint"
    assert _display_name("Business Standard", "business-standard.com", "X") == "Business Standard"


def test_one_malformed_entry_does_not_kill_the_feed():
    raw = b"""<?xml version="1.0"?><rss version="2.0"><channel>
      <item><title>Good story</title><link>https://example.com/a</link></item>
      <item><title>No link at all</title></item>
      <item><link>https://example.com/c</link></item>
    </channel></rss>"""
    articles = to_articles(raw, {"id": "s", "name": "Example", "tier": 2})
    assert [a.title for a in articles] == ["Good story"]
