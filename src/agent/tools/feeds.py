"""Feed fetching and normalization.

Design note discovered by probing, not assumed:
Google News RSS item links are opaque protobuf redirects whose target is only resolvable by
executing JavaScript -- the base64 blob is NOT a URL, and the interstitial page carries no
`data-n-au` attribute. So we cannot cheaply recover the publisher URL for aggregator items.

Two consequences, both handled:
  1. The `<source>` element DOES give us publication name and domain, which is what the brief
     actually requires ("publication name") and what the promotional-domain filter needs.
  2. Cluster election prefers direct publisher feeds (tier 1/2) over aggregator items (tier 3),
     so a Google link only ever surfaces when no direct feed carried the story -- and it is
     flagged `via_aggregator` so the template can label it honestly.
"""
from __future__ import annotations

import asyncio
import html
import re
import time
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import feedparser
import httpx
from dateutil import parser as dateparser

from ..models import Article, SourceHealth

IST = ZoneInfo("Asia/Kolkata")

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 FinTechIntelAgent/1.0"

# Tracking junk that makes two identical URLs look different.
_TRACKING = re.compile(
    r"^(utm_\w+|fbclid|gclid|igshid|mc_[ce]id|ref|ref_src|source|cmpid|CMP|at_medium"
    r"|at_campaign|__twitter_impression|spm|s_cid)$",
    re.IGNORECASE,
)
_TAGS = re.compile(r"<[^>]+>")
# Google News appends " - Publication" to every headline; we already have the publication.
_GNEWS_SUFFIX = re.compile(r"\s+-\s+[^-]{2,40}$")


def canonicalize(url: str) -> str:
    """Strip tracking params, fragments and trailing slashes so dedupe can hash on it."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return url.strip()
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query) if not _TRACKING.match(k)])
    netloc = parts.netloc.lower().removeprefix("www.")
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme or "https", netloc, path, query, ""))


def strip_html(text: str) -> str:
    """Tags out, entities decoded. Feeds double-escape freely, so unescape twice --
    `&amp;nbsp;` is common and one pass leaves `&nbsp;` sitting in the email body."""
    out = html.unescape(html.unescape(text or ""))
    return " ".join(_TAGS.sub(" ", out).split())


def parse_date(entry: Any, default_tz: ZoneInfo = IST) -> tuple[Optional[datetime], bool]:
    """Return (published_at, was_estimated).

    Feeds lie about dates or omit them entirely. Three tiers, in order of trust:

      1. feedparser's own struct_time -- the happy path.
      2. dateutil on the raw string. REQUIRED, not defensive: RBI publishes
         `Tue, 25 Aug 2026 19:05:00` with no timezone offset, which is invalid RFC-822,
         so feedparser silently returns None. Without this fallback every regulator story
         -- the highest-signal items we carry -- drops out of the 24h window unnoticed.
      3. Give up and flag as estimated, so the window filter treats it with suspicion
         instead of silently admitting week-old copy.

    A naive datetime is assumed to be in the publisher's local timezone (IST for all
    currently configured sources), then converted to UTC.
    """
    for field in ("published_parsed", "updated_parsed"):
        val = entry.get(field)
        if val:
            try:
                return datetime.fromtimestamp(time.mktime(val), tz=timezone.utc), False
            except (ValueError, OverflowError, TypeError):
                continue

    for field in ("published", "updated", "dc_date", "date"):
        raw = entry.get(field)
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            dt = dateparser.parse(raw.strip())
        except (ValueError, OverflowError, TypeError):
            continue
        if dt is None:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=default_tz)
        return dt.astimezone(timezone.utc), False

    return None, True


# Google News sometimes puts a bare hostname in <source><title>, which would print
# "bfsi.economictimes.indiatimes.com" where the brief asks for a publication name.
_DISPLAY_NAMES = {
    "economictimes.indiatimes.com": "Economic Times",
    "bfsi.economictimes.indiatimes.com": "ET BFSI",
    "livemint.com": "Mint",
    "business-standard.com": "Business Standard",
    "thehindubusinessline.com": "The Hindu BusinessLine",
    "thehindu.com": "The Hindu",
    "cnbctv18.com": "CNBC-TV18",
    "moneycontrol.com": "Moneycontrol",
    "financialexpress.com": "Financial Express",
    "fortuneindia.com": "Fortune India",
    "indianexpress.com": "The Indian Express",
    "ndtvprofit.com": "NDTV Profit",
    "businesstoday.in": "Business Today",
    "timesofindia.indiatimes.com": "The Times of India",
    "rbi.org.in": "Reserve Bank of India",
    "sebi.gov.in": "SEBI",
    "amfiindia.com": "AMFI",
    "npci.org.in": "NPCI",
}
_LOOKS_LIKE_HOST = re.compile(r"^[\w.-]+\.(com|in|org|net|gov\.in|org\.in|co\.in)$", re.I)


def _display_name(name: str, domain: str, default: str) -> str:
    """Prefer a human publication name; fall back through the domain map."""
    if name and not _LOOKS_LIKE_HOST.match(name):
        return name
    host = (domain or name).lower().removeprefix("www.")
    if host in _DISPLAY_NAMES:
        return _DISPLAY_NAMES[host]
    for known, label in _DISPLAY_NAMES.items():
        if host.endswith("." + known):
            return label
    return name or default


def _publication(entry: Any, default: str) -> tuple[str, str]:
    """(publication_name, domain). Google News carries a <source> element; feeds don't."""
    src = entry.get("source")
    if isinstance(src, dict):
        raw = strip_html(src.get("title") or "")
        domain = urlsplit(src.get("href") or "").netloc.lower().removeprefix("www.")
        if not domain and _LOOKS_LIKE_HOST.match(raw or ""):
            domain = raw.lower().removeprefix("www.")
        return _display_name(raw, domain, default), domain
    return default, urlsplit(entry.get("link") or "").netloc.lower().removeprefix("www.")


def to_articles(raw: bytes, source: dict[str, Any]) -> list[Article]:
    """Parse one feed body into Articles. Never raises on a malformed entry."""
    parsed = feedparser.parse(raw)
    out: list[Article] = []
    is_aggregator = source.get("tier", 2) >= 3
    source_tz = ZoneInfo(source.get("tz", "Asia/Kolkata"))
    for entry in parsed.entries:
        link = (entry.get("link") or "").strip()
        title = strip_html(entry.get("title") or "")
        if not link or not title:
            continue
        published_at, estimated = parse_date(entry, default_tz=source_tz)
        publication, domain = _publication(entry, source.get("name", "Unknown"))
        if is_aggregator:
            title = _GNEWS_SUFFIX.sub("", title).strip() or title
        try:
            out.append(Article(
                url=link,
                canonical_url=canonicalize(link),
                title=title,
                summary=strip_html(entry.get("summary") or entry.get("description") or "")[:2000],
                publication=publication,
                source_id=source["id"],
                tier=source.get("tier", 2),
                published_at=published_at,
                published_estimated=estimated,
                via_aggregator=is_aggregator,
                source_domain=domain,
            ))
        except Exception:
            continue          # one bad entry must never kill a whole feed
    return out


async def _fetch_one(
    client: httpx.AsyncClient, source: dict[str, Any], sem: asyncio.Semaphore
) -> tuple[dict[str, Any], Optional[bytes], Optional[str]]:
    async with sem:
        try:
            resp = await client.get(source["url"], timeout=source.get("timeout", 15))
            resp.raise_for_status()
            if not resp.content:
                return source, None, "empty response"
            return source, resp.content, None
        except httpx.HTTPStatusError as exc:
            return source, None, f"HTTP {exc.response.status_code}"
        except Exception as exc:
            return source, None, f"{type(exc).__name__}: {exc}"


async def fetch_all(
    sources: list[dict[str, Any]], max_concurrent: int = 8
) -> tuple[list[Article], list[SourceHealth]]:
    """Fetch every source concurrently. Partial failure is a normal outcome, not an error.

    Callers get whatever succeeded plus a health report; the digest footer discloses the gap
    so a degraded run is never mistaken for a quiet news day.
    """
    sem = asyncio.Semaphore(max_concurrent)
    articles: list[Article] = []
    health: list[SourceHealth] = []
    async with httpx.AsyncClient(
        headers={"User-Agent": UA}, follow_redirects=True, timeout=20
    ) as client:
        results = await asyncio.gather(
            *(_fetch_one(client, s, sem) for s in sources), return_exceptions=True
        )
    for res in results:
        if isinstance(res, BaseException):
            health.append(SourceHealth(
                source_id="unknown", name="unknown", ok=False, error=str(res)
            ))
            continue
        source, body, error = res
        if error or body is None:
            health.append(SourceHealth(
                source_id=source["id"], name=source["name"], ok=False, error=error
            ))
            continue
        items = to_articles(body, source)
        articles.extend(items)
        health.append(SourceHealth(
            source_id=source["id"], name=source["name"], ok=True, items=len(items)
        ))
    return articles, health
