"""Node 1-2: load learned context, then fetch every source."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from ..config import get_settings, load_policy, load_sources, load_watchlist
from ..models import SourceHealth
from ..state import DigestState
from ..store.db import Store
from ..tools.feeds import fetch_all


def load_context(state: DigestState, store: Store) -> DigestState:
    """Establish the time window and load everything the agent has learned so far.

    The window is the crux. The brief says "last 24 hours", but anchoring on `now - 24h`
    means a failed run silently loses a day of news forever. We anchor on the watermark --
    the newest article we successfully processed -- capped so that recovering from a long
    outage doesn't produce a 200-story catch-up email.
    """
    policy = load_policy()
    now = datetime.now(timezone.utc)
    nominal = timedelta(hours=policy["window"]["nominal_hours"])
    max_catchup = timedelta(hours=policy["window"]["max_catchup_hours"])

    if state.window_start and state.window_end:
        # A --replay run pins its own window; don't let the watermark move it.
        replay = True
    else:
        replay = False

    watermark = store.get_watermark()
    if replay:
        pass
    elif watermark is None:
        window_start = now - nominal
    else:
        window_start = max(watermark, now - max_catchup)
        state.catching_up = (now - watermark) > nominal * 1.5

    if not replay:
        state.window_start, state.window_end = window_start, now
    state.digest_id = state.digest_id or _digest_id(state, now)

    rank = policy["ranking"]
    state.source_scores = store.source_scores(
        alpha=rank["source_prior_alpha"], beta=rank["source_prior_beta"]
    )
    state.entity_weights = store.entity_weights()
    state.topic_weights = store.topic_weights()
    state.exemplars = [dict(r) for r in store.exemplars()]
    # Rendered in the email footer so the reader can see the loop closed.
    state.learning_note = store.get_kv("learning_note", "") or ""
    return state


def _digest_id(state: DigestState, now: datetime) -> str:
    """Idempotency key. A retry on the same day must not send a second email."""
    from zoneinfo import ZoneInfo
    local = now.astimezone(ZoneInfo(load_policy()["digest"]["timezone"]))
    if state.mode == "breaking":
        return f"breaking-{local:%Y%m%d-%H%M}"
    return f"digest-{local:%Y%m%d}"


def _search_sources(state: DigestState) -> list[dict]:
    """Build one Google News query per watchlist entity, highest-weighted entities first.

    Capped by `max_entities`: 31 entities is more latency than the marginal recall is worth,
    and which entities make the cut is itself a learned decision.
    """
    cfg = load_sources().get("search", {})
    if not cfg.get("enabled"):
        return []
    wl = load_watchlist()
    names = [e["name"] for g in ("banks", "asset_managers") for e in wl.get(g, [])]
    names.sort(key=lambda n: state.entity_weights.get(n, 1.0), reverse=True)
    out = []
    for name in names[: cfg.get("max_entities", 20)]:
        out.append({
            "id": f"search:{name}",
            "name": "Google News",
            "url": cfg["template"].format(
                query=name.replace(" ", "+"), window=cfg.get("window", "1d")
            ),
            "tier": cfg.get("tier", 3),
            "timeout": cfg.get("timeout", 15),
        })
    return out


def ingest(state: DigestState, store: Store) -> DigestState:
    """Fetch all feeds + entity searches. Partial failure is a normal, reported outcome."""
    policy = load_policy()["resilience"]
    settings = get_settings()

    configured = [s for s in load_sources()["feeds"] if s.get("enabled", True)]
    configured += _search_sources(state)

    live, skipped = [], []
    for src in configured:
        (skipped if store.circuit_open(src["id"]) else live).append(src)

    articles, health = asyncio.run(
        fetch_all(live, max_concurrent=settings.max_concurrent_fetches)
    )

    for src in skipped:
        health.append(SourceHealth(
            source_id=src["id"], name=src["name"], ok=False,
            error="circuit open (recent repeated failures)", skipped_open_circuit=True,
        ))

    for h in health:
        if not h.skipped_open_circuit:
            store.record_fetch(
                h.source_id, h.ok, h.error or "",
                threshold=policy["circuit_breaker_failures"],
                cooldown_hours=policy["circuit_breaker_cooldown_hours"],
            )

    state.articles = articles
    state.source_health = health
    state.note("fetched", len(articles))

    if not articles:
        state.errors.append("no articles fetched from any source")
    return state
