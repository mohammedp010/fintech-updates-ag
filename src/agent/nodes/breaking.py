"""The interrupt gate.

An hourly sweep that emails whatever it finds is not an alerting system, it is spam, and
the first week of it teaches the reader to ignore the agent entirely. Interrupting someone's
morning has to be rare enough that the interruption itself carries information.

Four conditions, all of which must hold:

  1. materiality 5 only -- licence revocation, bank failure, a major M&A, an enforcement
     action with teeth. Not "significant". Not "interesting".
  2. not already sent -- a story carried in this morning's digest is not breaking.
  3. at most `max_per_day` interrupts, so a chaotic news day cannot become a chaotic inbox.
  4. silence around the daily send -- inside the suppression window the digest is minutes
     away and will carry the story anyway.

Failing any of them is a *successful* run that sends nothing, which is why this returns
state rather than raising.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from ..config import load_policy
from ..state import DigestState
from ..store.db import Store

log = logging.getLogger(__name__)

BREAKING_MATERIALITY = 5
MAX_PER_DAY = 2
SUPPRESSION_MINUTES = 90


def _minutes_to_send(now: datetime, cfg: dict) -> float:
    """Signed minutes between now and today's scheduled digest."""
    send_at = now.replace(hour=cfg["send_hour"], minute=cfg["send_minute"],
                          second=0, microsecond=0)
    return abs((send_at - now).total_seconds()) / 60.0


def gate(state: DigestState, store: Store, now: datetime | None = None) -> DigestState:
    """Reduce `state.stories` to what genuinely justifies an interrupt, or to nothing."""
    cfg = load_policy()["digest"]
    tz = ZoneInfo(cfg["timezone"])
    now = now or datetime.now(tz)

    urgent = [s for s in state.stories
              if s.classification.materiality >= BREAKING_MATERIALITY]
    state.stories, state.also_noted = urgent, []

    if not urgent:
        state.note("breaking_suppressed_nothing_urgent", 1)
        state.fatal = True                      # a no-op run, not a failure
        return state

    if _minutes_to_send(now, cfg) <= SUPPRESSION_MINUTES:
        # The digest is imminent or just went out; it carries this story either way.
        state.stories = []
        state.note("breaking_suppressed_near_digest", 1)
        state.fatal = True
        return state

    sent_today = store.breaking_count(now.date().isoformat())
    if sent_today >= MAX_PER_DAY:
        state.stories = []
        state.note("breaking_suppressed_daily_cap", 1)
        state.fatal = True
        return state

    # One interrupt carries one story. Two "urgent" items in an email is a digest.
    state.stories = urgent[:1]
    state.note("breaking_fired", 1)
    log.warning("breaking: %s", state.stories[0].title)
    return state
